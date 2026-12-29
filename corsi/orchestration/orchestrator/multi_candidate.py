# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Evaluate several independent candidates from one round input."""

from dataclasses import dataclass

from corsi.contracts.models import (
    AttemptStatus,
    AttemptSummary,
    DiagnoseInput,
    FilterInput,
    GateInput,
    RolloutInput,
    SelectInput,
    Stage,
)
from corsi.kernel.batching import FAILURES
from corsi.kernel.dispatch.worker import encode
from corsi.substrate.metering.llm_meter import BudgetExhausted


def _compares_candidate_values(runtime) -> bool:
    from collections.abc import Mapping

    from corsi.kernel.runtime import operator_class

    spec = runtime.operator_spec("filter")
    items = spec if isinstance(spec, list) else ([spec] if spec is not None else [])
    for item in items:
        target = operator_class(item) if isinstance(item, Mapping) else item
        if getattr(target, "comparison_inputs", False):
            return True
    return False


def _unpack_edit_result(value, parent: str):
    snap_or_id, receipt = value
    snap_id = snap_or_id.snapshot_id if hasattr(snap_or_id, "snapshot_id") else snap_or_id
    candidate = snap_id if snap_id != parent else None
    tool_artifacts = tuple(getattr(receipt, "tool_artifacts", ()) or ())
    return candidate, tool_artifacts


@dataclass(frozen=True)
class _PipelineTask:
    stage: str
    attempt: str
    candidate: str | None = None
    child_report: dict | None = None
    parent_report: dict | None = None


class MultiCandidateOrchestrator:
    def run(self, ctx):
        baseline = ctx.runtime.evaluate("baseline", ctx.root, "val")
        if not baseline["complete"]:
            return ctx.runtime.finish(ctx.runtime.stop_reason() or "baseline_failed", [])
        runtime, initial = ctx.runtime, [ctx.root]
        config = dict(ctx.config)
        versions, history = list(initial), []

        def finish(reason):
            for version in runtime.accepted_versions():
                if version not in versions:
                    versions.append(version)
            return runtime.finish(reason, versions)

        start, state = runtime.import_round("multi_candidate", rescore="versions")
        if state:
            versions, history = state["versions"], state["history"]
        for index in runtime.rounds("multi_candidate", start):
            stop = runtime.stop_reason()
            if stop and not runtime.started(f"attempt-{index}-candidate-0"):
                return finish(stop)
            try:
                attempts = self.round(runtime, index, versions, history, config)
            except BudgetExhausted as exc:
                return finish(str(exc))
            for attempt in attempts:
                event = runtime.terminal(attempt)
                runtime.record_experience(event)
                if event["status"] == "promoted":
                    versions.append(event["candidate"]["snapshot_id"])
                history.append(
                    AttemptSummary(
                        attempt,
                        event.get("parent", {}).get("snapshot_id"),
                        event.get("candidate", {}).get("snapshot_id"),
                        AttemptStatus(event["status"]),
                        event["status"],
                        Stage(event["stage"]) if "stage" in event else None,
                    )
                )
            runtime.commit_round("multi_candidate", index, dict(versions=versions, history=history), versions)
        return finish(runtime.stop_reason() or "attempt_limit")

    @staticmethod
    def round(runtime, index, versions, history, config):
        round_id = f"multi-candidate-{index}"
        completed = runtime.load_record(f"{round_id}:finished")
        if completed is not None:
            return completed["attempts"]
        first = f"attempt-{index}-candidate-0"
        runtime.start(first)
        ctx = runtime.context(first)
        select_state = runtime.load_state(f"{round_id}:select-input")
        if select_state is None:
            select_state = runtime.save_state(
                key=f"{round_id}:select-input",
                value=dict(
                    versions=runtime.versions(versions),
                    history=tuple(history),
                ),
            )
        try:
            choice = runtime.compute(
                f"{first}:select",
                runtime.operator_spec("select"),
                request=SelectInput(
                    versions=tuple(select_state["versions"]),
                    history=tuple(select_state["history"]),
                ),
                slot="select",
                role="select",
            )
            parent = choice.parent_id
            rollout_in = runtime.rollout_input(first, parent, ctx)
            rollout_plan = runtime.compute(
                f"{first}:rollout",
                runtime.operator_spec("rollout"),
                request=RolloutInput(
                    parent_id=parent,
                    tasks=rollout_in["tasks"],
                    cached_results=rollout_in["cached"],
                ),
                slot="rollout",
                role="rollout",
            )
            rollout = runtime.rollout(f"{first}:train", parent, plan=rollout_plan, attempt=first).report
            diagnosis = runtime.compute(
                f"{first}:diagnose",
                runtime.operator_spec("diagnose"),
                request=DiagnoseInput(parent=runtime.view(parent), rollout=rollout),
                slot="diagnose",
                role="diagnose",
            )
            plan = runtime.record(f"{round_id}:optimize-plan", dict(candidate_count=config["candidate_count"]))
        except FAILURES as exc:
            runtime.fail(first, str(exc))
            runtime.record(f"{round_id}:finished", dict(attempts=[first]))
            return [first]
        attempts = [f"attempt-{index}-candidate-{slot}" for slot in range(plan["candidate_count"])]
        compare = _compares_candidate_values(runtime)
        if config.get("pipeline") and not compare:
            return MultiCandidateOrchestrator._run_pipelined_round(
                runtime, round_id, attempts, first, parent, diagnosis, rollout, history
            )
        opt_spec = runtime.operator_spec("optimize")
        for slot, attempt in enumerate(attempts):
            runtime.start(attempt)
            runtime.record(
                f"{attempt}:batch",
                dict(batch_id=round_id, slot=slot, source_attempt=first, parent_snapshot_id=parent),
            )
            if slot:
                runtime.inherit(attempt, first, ("select", "rollout", "diagnose"))
            if runtime.terminal(attempt) is not None:
                continue
            try:
                runtime.edit(
                    f"{attempt}:optimize",
                    parent,
                    opt_spec,
                    request=diagnosis,
                    origin_parent_id=parent,
                    slot="optimize",
                )
            except FAILURES as exc:
                runtime.fail(attempt, str(exc))
        runtime.record(f"{round_id}:generated", dict(attempts=attempts))
        runtime.checkpoint("multi_candidate:generated")
        valid = []
        screened = []
        parent_view = runtime.view(parent)
        flt_spec = runtime.operator_spec("filter")
        for attempt in attempts:
            if runtime.terminal(attempt) is not None:
                # A completed earlier slot still contributes its original verdict on resume.
                has_filter = runtime.load_record(f"{attempt}:filter") is not None
                if compare and has_filter and runtime.result(f"{attempt}:filter").accepted:
                    cand_id, _ = _unpack_edit_result(runtime.result(f"{attempt}:optimize"), parent)
                    if cand_id is not None:
                        screened.append(cand_id)
                continue
            candidate, tool_artifacts = _unpack_edit_result(runtime.result(f"{attempt}:optimize"), parent)
            try:
                if candidate is None and not tool_artifacts:
                    runtime.finish_attempt(attempt, "no_change", "No actual diff", parent=parent)
                    continue
                if candidate is not None:
                    diff = runtime.state.diff(candidate, against=parent)
                    mutation = {"snapshot_id": candidate, "diff": encode(diff.files)}
                    runtime.record_candidate(attempt, parent, mutation, rollout)
                    cand_view = runtime.view(candidate)
                    filter_diff = diff
                else:
                    cand_view = parent_view
                    filter_diff = ()
                check = runtime.compute(
                    f"{attempt}:filter",
                    flt_spec,
                    request=FilterInput(
                        parent=parent_view,
                        candidate=cand_view,
                        diff=filter_diff,
                        rollout=rollout,
                        screened_siblings=tuple(screened) if compare else (),
                        tool_artifacts=tuple(tool_artifacts or ()),
                    ),
                    target_snapshot_id=candidate,
                    slot="filter",
                    role="filter",
                )
                if check.accepted:
                    if candidate is None:
                        runtime.finish_attempt(attempt, "no_change", "No actual diff", parent=parent)
                    else:
                        valid.append(attempt)
                        screened.append(candidate)
                else:
                    runtime.finish_attempt(attempt, "rejected_filter", check.reason, parent=parent, candidate=candidate)
            except FAILURES as exc:
                runtime.fail(attempt, str(exc))
        gate_spec = runtime.operator_spec("gate")
        for attempt in valid:
            candidate, _ = _unpack_edit_result(runtime.result(f"{attempt}:optimize"), parent)
            try:
                child_report, parent_report = runtime.gate_reports(attempt, parent, candidate)
                decision = runtime.compute(
                    f"{attempt}:gate",
                    gate_spec,
                    request=GateInput(
                        candidate_val=child_report,
                        parent_val=parent_report,
                    ),
                    target_snapshot_id=candidate,
                    slot="gate",
                    role="gate",
                )
                runtime.conclude_gate(
                    attempt,
                    parent,
                    candidate,
                    decision,
                    (parent_report, child_report),
                    accept=decision.accepted,
                )
            except FAILURES as exc:
                runtime.fail(attempt, str(exc))
        runtime.record(f"{round_id}:finished", dict(attempts=attempts))
        return attempts

    @staticmethod
    def _run_pipelined_round(runtime, round_id, attempts, first, parent, diagnosis, rollout, history):
        """L1 candidate-level streaming overlap across Optimize -> Filter -> Evaluate -> Gate."""
        opt_spec = runtime.operator_spec("optimize")
        flt_spec = runtime.operator_spec("filter")
        gate_spec = runtime.operator_spec("gate")
        parent_view = runtime.view(parent)
        pending: dict[object, _PipelineTask] = {}
        eval_cache: dict[str, object] = {}

        def _submit_gate(attempt_id: str, cand_id: str, child_report: dict, parent_report: dict) -> None:
            from corsi.contracts.validation import validate_gate_inputs

            try:
                validated_child, validated_parent = validate_gate_inputs(
                    child_report,
                    parent_report,
                    candidate_id=cand_id,
                    parent_id=parent,
                    conditions=parent_report["conditions"],
                )
            except FAILURES as exc:
                runtime.fail(attempt_id, str(exc))
                return
            gate_handle = runtime.submit_compute(
                f"{attempt_id}:gate",
                gate_spec,
                request=GateInput(
                    candidate_val=validated_child,
                    parent_val=validated_parent,
                ),
                target_snapshot_id=cand_id,
                slot="gate",
                role="gate",
            )
            pending[gate_handle] = _PipelineTask(
                stage="gate",
                attempt=attempt_id,
                candidate=cand_id,
                child_report=validated_child,
                parent_report=validated_parent,
            )

        for slot, attempt in enumerate(attempts):
            runtime.start(attempt)
            runtime.record(
                f"{attempt}:batch",
                dict(batch_id=round_id, slot=slot, source_attempt=first, parent_snapshot_id=parent),
            )
            if slot:
                runtime.inherit(attempt, first, ("select", "rollout", "diagnose"))
            if runtime.terminal(attempt) is not None:
                continue
            handle = runtime.submit_edit(
                f"{attempt}:optimize",
                parent,
                opt_spec,
                request=diagnosis,
                origin_parent_id=parent,
                slot="optimize",
            )
            pending[handle] = _PipelineTask(stage="optimize", attempt=attempt)

        while pending:
            done = runtime.wait_any(list(pending))
            task = pending.pop(done)
            outcome = done.result()
            if outcome.failed:
                if task.stage == "eval_parent":
                    reason = str(outcome.error)
                    eval_cache["parent_failed"] = reason
                    for queued_attempt, _cand_id, _child_report in eval_cache.pop("waiting_parent", ()):
                        runtime.fail(queued_attempt, reason)
                else:
                    runtime.fail(task.attempt, str(outcome.error))
                continue
            if task.stage == "optimize":
                candidate, tool_artifacts = _unpack_edit_result(outcome.value, parent)
                if candidate is None and not tool_artifacts:
                    runtime.finish_attempt(task.attempt, "no_change", "No actual diff", parent=parent)
                    continue
                try:
                    if candidate is not None:
                        diff = runtime.state.diff(candidate, against=parent)
                        mutation = {"snapshot_id": candidate, "diff": encode(diff.files)}
                        runtime.record_candidate(task.attempt, parent, mutation, rollout)
                        cand_view = runtime.view(candidate)
                        filter_diff = diff
                    else:
                        cand_view = parent_view
                        filter_diff = ()
                except FAILURES as exc:
                    runtime.fail(task.attempt, str(exc))
                    continue
                handle = runtime.submit_compute(
                    f"{task.attempt}:filter",
                    flt_spec,
                    request=FilterInput(
                        parent=parent_view,
                        candidate=cand_view,
                        diff=filter_diff,
                        rollout=rollout,
                        tool_artifacts=tuple(tool_artifacts or ()),
                    ),
                    target_snapshot_id=candidate,
                    slot="filter",
                    role="filter",
                )
                pending[handle] = _PipelineTask(stage="filter", attempt=task.attempt, candidate=candidate)
            elif task.stage == "filter":
                if not outcome.value.accepted or task.candidate is None:
                    runtime.finish_attempt(
                        task.attempt,
                        "no_change" if outcome.value.accepted else "rejected_filter",
                        outcome.value.reason,
                        parent=parent,
                        candidate=task.candidate,
                    )
                    continue
                if "parent_failed" in eval_cache:
                    runtime.fail(task.attempt, eval_cache["parent_failed"])
                    continue
                # Stream validation evaluation immediately while sibling optimizes continue.
                if "parent" not in eval_cache:
                    parent_handle = runtime.submit_evaluation(
                        f"{first}:parent-val", parent, "val", attempt=first
                    )
                    eval_cache["parent"] = parent_handle
                    pending[parent_handle] = _PipelineTask(stage="eval_parent", attempt=first)
                child_eval = runtime.submit_evaluation(
                    f"{task.attempt}:candidate-val", task.candidate, "val", attempt=task.attempt
                )
                pending[child_eval] = _PipelineTask(
                    stage="eval_child", attempt=task.attempt, candidate=task.candidate
                )
            elif task.stage == "eval_parent":
                eval_cache["parent_report"] = outcome.value
                for queued_attempt, cand_id, child_report in eval_cache.pop("waiting_parent", ()):
                    _submit_gate(queued_attempt, cand_id, child_report, outcome.value)
            elif task.stage == "eval_child":
                if "parent_failed" in eval_cache:
                    runtime.fail(task.attempt, eval_cache["parent_failed"])
                    continue
                child_report = outcome.value
                if "parent_report" in eval_cache:
                    _submit_gate(task.attempt, task.candidate, child_report, eval_cache["parent_report"])
                else:
                    eval_cache.setdefault("waiting_parent", []).append(
                        (task.attempt, task.candidate, child_report)
                    )
            else:
                decision = outcome.value
                try:
                    runtime.conclude_gate(
                        task.attempt,
                        parent,
                        task.candidate,
                        decision,
                        (task.parent_report, task.child_report),
                        accept=decision.accepted,
                    )
                except FAILURES as exc:
                    runtime.fail(task.attempt, str(exc))
        runtime.record(f"{round_id}:finished", dict(attempts=attempts))
        return attempts


Orchestrator = MultiCandidateOrchestrator


def prepare(config, **requirements):
    return normalize_config(config), {}, False


def normalize_config(config):
    from corsi.substrate.configuration import fields, integer

    config = fields(config, dict(candidate_count=1, pipeline=False))
    integer(config["candidate_count"], "candidate_count", 1)
    if not isinstance(config["pipeline"], bool):
        raise ValueError("pipeline must be a boolean")
    return config
