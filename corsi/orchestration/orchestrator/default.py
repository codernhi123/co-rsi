# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Default serial search; runtime owns execution and durable facts."""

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
from corsi.contracts.validation import InvalidEvaluationResult, InvalidOperatorOutput
from corsi.kernel.dispatch.worker import ExecutionFailed, encode
from corsi.substrate.metering.llm_meter import BudgetExhausted
from corsi.substrate.storage.snapshot_store import ScopeViolation


class DefaultOrchestrator:
    def run(self, ctx):
        baseline = ctx.runtime.evaluate("baseline", ctx.root, "val")
        if not baseline["complete"]:
            return ctx.runtime.finish(ctx.runtime.stop_reason() or "baseline_failed", [])
        runtime = ctx.runtime
        versions = [ctx.root]
        history = []
        start, state = runtime.import_round("default", rescore="versions")
        if state:
            versions, history = state["versions"], state["history"]
        for index in runtime.rounds("default", start):
            attempt = f"attempt-{index}"
            event = runtime.terminal(attempt)
            if event is None:
                if not runtime.started(attempt):
                    stop = runtime.stop_reason()
                    if stop:
                        return runtime.finish(stop, versions)
                runtime.start(attempt)
                try:
                    self.attempt(runtime, attempt, versions, history)
                except BudgetExhausted as exc:
                    return runtime.finish(str(exc), versions)
                except (
                    ExecutionFailed,
                    InvalidOperatorOutput,
                    InvalidEvaluationResult,
                    ScopeViolation,
                    TimeoutError,
                ) as exc:
                    runtime.fail(attempt, str(exc))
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
            runtime.commit_round("default", index, dict(versions=versions, history=history), versions)
        return runtime.finish(runtime.stop_reason() or "attempt_limit", versions)

    @staticmethod
    def attempt(runtime, attempt, versions, history):
        ctx = runtime.context(attempt)
        suffix = attempt.rsplit("-", 1)[1] if attempt.startswith("attempt-") else ""
        step = int(suffix) if suffix.isdigit() else len(history)
        choice = runtime.compute(
            f"{attempt}:select",
            runtime.operator_spec("select"),
            request=SelectInput(
                step=step,
                versions=tuple(runtime.selection_versions(attempt, versions)),
                history=tuple(history),
            ),
            slot="select",
            role="select",
        )
        parent = choice.parent_id
        rollout_in = runtime.rollout_input(attempt, parent, ctx)
        plan = runtime.compute(
            f"{attempt}:rollout",
            runtime.operator_spec("rollout"),
            request=RolloutInput(
                parent_id=parent,
                tasks=rollout_in["tasks"],
                cached_results=rollout_in["cached"],
            ),
            slot="rollout",
            role="rollout",
        )
        report = runtime.rollout(f"{attempt}:train", parent, plan=plan, attempt=attempt).report
        parent_view = runtime.view(parent)
        diagnosis = runtime.compute(
            f"{attempt}:diagnose",
            runtime.operator_spec("diagnose"),
            request=DiagnoseInput(parent=parent_view, rollout=report),
            slot="diagnose",
            role="diagnose",
        )
        cand_snap, receipt = runtime.edit(
            f"{attempt}:optimize",
            parent,
            runtime.operator_spec("optimize"),
            request=diagnosis,
            origin_parent_id=parent,
            slot="optimize",
        )
        candidate = cand_snap.snapshot_id if cand_snap.snapshot_id != parent else None
        tool_artifacts = tuple(getattr(receipt, "tool_artifacts", ()) or ())
        if candidate is None and not tool_artifacts:
            decline = runtime.artifact(f"{attempt}:optimize", "optimize-no-change")
            reason = decline.get("reason") if isinstance(decline, dict) else None
            if not isinstance(reason, str) or not reason.strip():
                reason = "No actual diff"
            runtime.finish_attempt(attempt, "no_change", reason, parent=parent)
            return
        if candidate is not None:
            diff = runtime.state.diff(candidate, against=parent)
            mutation = {"snapshot_id": candidate, "diff": encode(diff.files)}
            runtime.record_candidate(attempt, parent, mutation, report)
            cand_view = runtime.view(candidate)
            filter_diff = diff
        else:
            cand_view = parent_view
            filter_diff = ()
        filter_extra: dict = {}
        filter_spec = runtime.operator_spec("filter")
        if candidate is not None:
            from corsi.orchestration.capabilities import prepare_filter_probe

            filter_extra = prepare_filter_probe(
                runtime,
                attempt,
                candidate,
                filter_spec,
                parent_view,
                cand_view,
                filter_diff,
                report,
                ctx,
            )
        check = runtime.compute(
            f"{attempt}:filter",
            filter_spec,
            request=FilterInput(
                parent=parent_view,
                candidate=cand_view,
                diff=filter_diff,
                rollout=report,
                candidate_report=filter_extra.get("candidate_report"),
                tool_artifacts=tool_artifacts,
            ),
            target_snapshot_id=candidate,
            slot="filter",
            role="filter",
        )
        if not check.accepted:
            runtime.finish_attempt(attempt, "rejected_filter", check.reason, parent=parent, candidate=candidate)
            return
        if candidate is None:
            runtime.finish_attempt(attempt, "no_change", "No actual diff", parent=parent)
            return
        child_report, parent_report = runtime.gate_reports(attempt, parent, candidate)
        decision = runtime.compute(
            f"{attempt}:gate",
            runtime.operator_spec("gate"),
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


Orchestrator = DefaultOrchestrator


def normalize_config(config):
    from corsi.substrate.configuration import fields, integer, text

    result = fields(config, dict(edit_budget=None, max_evidence_chars=None, objective=None))
    if result["edit_budget"] is not None:
        integer(result["edit_budget"], "edit_budget", 1)
    else:
        result.pop("edit_budget")
    if result["max_evidence_chars"] is not None:
        integer(result["max_evidence_chars"], "max_evidence_chars", 1)
    else:
        result.pop("max_evidence_chars")
    if result["objective"] is not None:
        text(result["objective"], "objective")
    else:
        result.pop("objective")
    return result


def prepare(config, **requirements):
    return normalize_config(config), {}, False
