# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Default serial search; runtime owns execution and durable facts."""

from corsi.contracts.models import AttemptStatus, AttemptSummary, Stage
from corsi.contracts.validation import InvalidEvaluationResult, InvalidOperatorOutput
from corsi.kernel.execution.supervisor import ExecutionFailed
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
        ops = runtime.operators
        choice = runtime.call(
            ops.select,
            key=f"{attempt}:select",
            stage_input=dict(
                attempt=attempt,
                versions=runtime.selection_versions(attempt, versions),
                history=tuple(history),
                ctx=ctx,
            ),
        )
        parent = choice.parent_id
        report = runtime.call(
            ops.rollout,
            key=f"{attempt}:rollout",
            stage_input=runtime.rollout_input(attempt, parent, ctx),
        )
        common = dict(attempt=attempt, parent=parent, ctx=ctx)
        diagnosis = runtime.call(ops.diagnose, key=f"{attempt}:diagnose", stage_input=dict(common, report=report))
        mutation = runtime.call(
            ops.optimize,
            key=f"{attempt}:optimize",
            stage_input=dict(common, diagnosis=diagnosis, history=tuple(history)),
        )
        candidate = mutation["snapshot_id"]
        if candidate is None and "benchmark_tool_artifacts" not in mutation:
            decline = runtime.artifact(f"{attempt}:optimize", "optimize-no-change")
            reason = decline.get("reason") if isinstance(decline, dict) else None
            if not isinstance(reason, str) or not reason.strip():
                reason = "No actual diff"
            runtime.finish_attempt(attempt, "no_change", reason, parent=parent)
            return
        if candidate is not None:
            runtime.record_candidate(attempt, parent, mutation, report)
        check = runtime.call(
            ops.filter,
            key=f"{attempt}:filter",
            stage_input=dict(common, mutation=mutation, report=report, history=tuple(history)),
        )
        if not check.accepted:
            runtime.finish_attempt(attempt, "rejected_filter", check.reason, parent=parent, candidate=candidate)
            return
        if candidate is None:
            runtime.finish_attempt(attempt, "no_change", "No actual diff", parent=parent)
            return
        child_report, parent_report = runtime.gate_reports(attempt, parent, candidate)
        decision = runtime.call(
            ops.gate,
            key=f"{attempt}:gate",
            stage_input=dict(common, child_report=child_report, parent_report=parent_report),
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
