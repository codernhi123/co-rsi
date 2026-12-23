# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Evaluate several independent candidates from one round input."""

from dataclasses import dataclass

from corsi.contracts.models import AttemptStatus, AttemptSummary, Stage
from corsi.kernel.batching import FAILURES
from corsi.substrate.metering.llm_meter import BudgetExhausted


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
        ctx, ops = runtime.context(first), runtime.operators
        select_input = runtime.load_state(f"{round_id}:select-input")
        if select_input is None:
            select_input = runtime.save_state(
                key=f"{round_id}:select-input",
                value=dict(
                    attempt=first,
                    versions=runtime.versions(versions),
                    history=tuple(history),
                    ctx=ctx,
                ),
            )
        try:
            choice = runtime.call(
                ops.select,
                key=f"{first}:select",
                stage_input=select_input,
            )
            parent = choice.parent_id
            rollout = runtime.call(
                ops.rollout,
                key=f"{first}:rollout",
                stage_input=runtime.rollout_input(first, parent, ctx),
            )
            diagnosis = runtime.call(
                ops.diagnose,
                key=f"{first}:diagnose",
                stage_input=dict(attempt=first, parent=parent, ctx=ctx, report=rollout),
            )
            plan = runtime.record(f"{round_id}:optimize-plan", dict(candidate_count=config["candidate_count"]))
        except FAILURES as exc:
            runtime.fail(first, str(exc))
            runtime.record(f"{round_id}:finished", dict(attempts=[first]))
            return [first]
        attempts = [f"attempt-{index}-candidate-{slot}" for slot in range(plan["candidate_count"])]
        if config.get("pipeline") and not ops.compares_candidate_values():
            return MultiCandidateOrchestrator._run_pipelined_round(
                runtime, round_id, attempts, first, parent, diagnosis, rollout, history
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
            try:
                runtime.call(
                    ops.optimize,
                    key=f"{attempt}:optimize",
                    stage_input=dict(
                        attempt=attempt,
                        parent=parent,
                        diagnosis=diagnosis,
                        ctx=runtime.context(attempt),
                        history=tuple(history),
                    ),
                )
            except FAILURES as exc:
                runtime.fail(attempt, str(exc))
        runtime.record(f"{round_id}:generated", dict(attempts=attempts))
        runtime.checkpoint("multi_candidate:generated")
        valid = []
        screened = []
        compare = ops.compares_candidate_values()
        for attempt in attempts:
            if runtime.terminal(attempt) is not None:
                # A completed earlier slot still contributes its original verdict on resume.
                if (
                    compare
                    and runtime.load_record(f"{attempt}:filter")
                    and runtime.result(f"{attempt}:filter").accepted
                ):
                    screened.append(runtime.result(f"{attempt}:optimize")["snapshot_id"])
                continue
            mutation = runtime.result(f"{attempt}:optimize")
            candidate = mutation["snapshot_id"]
            try:
                if candidate is None:
                    runtime.finish_attempt(attempt, "no_change", "No actual diff", parent=parent)
                    continue
                runtime.record_candidate(attempt, parent, mutation, rollout)
                check = runtime.call(
                    ops.filter,
                    key=f"{attempt}:filter",
                    stage_input=dict(
                        attempt=attempt,
                        parent=parent,
                        mutation=mutation,
                        report=rollout,
                        ctx=runtime.context(attempt),
                        history=tuple(history),
                        **({"screened_siblings": tuple(screened)} if compare else {}),
                    ),
                )
                if check.accepted:
                    valid.append(attempt)
                    screened.append(candidate)
                else:
                    runtime.finish_attempt(attempt, "rejected_filter", check.reason, parent=parent, candidate=candidate)
            except FAILURES as exc:
                runtime.fail(attempt, str(exc))
        for attempt in valid:
            candidate = runtime.result(f"{attempt}:optimize")["snapshot_id"]
            try:
                child_report, parent_report = runtime.gate_reports(attempt, parent, candidate)
                decision = runtime.call(
                    ops.gate,
                    key=f"{attempt}:gate",
                    stage_input=dict(
                        attempt=attempt,
                        parent=parent,
                        ctx=runtime.context(attempt),
                        child_report=child_report,
                        parent_report=parent_report,
                    ),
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
        ops = runtime.operators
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
            gate_handle = runtime.submit_call(
                ops.gate,
                key=f"{attempt_id}:gate",
                stage_input=dict(
                    attempt=attempt_id,
                    parent=parent,
                    ctx=runtime.context(attempt_id),
                    child_report=validated_child,
                    parent_report=validated_parent,
                ),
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
            handle = runtime.submit_call(
                ops.optimize,
                key=f"{attempt}:optimize",
                stage_input=dict(
                    attempt=attempt,
                    parent=parent,
                    diagnosis=diagnosis,
                    ctx=runtime.context(attempt),
                    history=tuple(history),
                ),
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
                mutation = outcome.value
                candidate = mutation["snapshot_id"]
                if candidate is None:
                    runtime.finish_attempt(task.attempt, "no_change", "No actual diff", parent=parent)
                    continue
                try:
                    runtime.record_candidate(task.attempt, parent, mutation, rollout)
                except FAILURES as exc:
                    runtime.fail(task.attempt, str(exc))
                    continue
                handle = runtime.submit_call(
                    ops.filter,
                    key=f"{task.attempt}:filter",
                    stage_input=dict(
                        attempt=task.attempt,
                        parent=parent,
                        mutation=mutation,
                        report=rollout,
                        ctx=runtime.context(task.attempt),
                        history=tuple(history),
                    ),
                )
                pending[handle] = _PipelineTask(stage="filter", attempt=task.attempt, candidate=candidate)
            elif task.stage == "filter":
                if not outcome.value.accepted:
                    runtime.finish_attempt(
                        task.attempt,
                        "rejected_filter",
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
