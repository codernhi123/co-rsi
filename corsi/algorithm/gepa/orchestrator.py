# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Population search policy composed from managed operator calls."""

import json
from dataclasses import replace

from corsi.contracts.models import AttemptStatus, AttemptSummary, Stage
from corsi.kernel.batching import FAILURES
from corsi.kernel.dispatch.worker import decode
from corsi.kernel.evaluation.facts import task_scores
from corsi.orchestration.context import runtime_max_attempts, runtime_seed
from corsi.orchestration.operator.shared.optimization_object import derive_instruction_defaults
from corsi.substrate.metering.llm_meter import BudgetExhausted

from .config import budget
from .config import normalize_population as _normalize_config
from .config import prepare as prepare

normalize_config = _normalize_config
RETIRES_ORCHESTRATOR_SEED = True


def derive_operator_defaults(scope, operators):
    derive_instruction_defaults(
        scope,
        operators,
        diagnose_names=(
            {"gepa_reflection"},
            {("corsi.algorithm.gepa.operators.diagnose.gepa_reflection_diagnoser", "GEPAReflectionDiagnoser")},
        ),
        optimize_names=(
            {"gepa_instruction"},
            {("corsi.algorithm.gepa.operators.optimize.gepa_instruction", "GEPAInstructionMutator")},
        ),
    )


class PopulationOrchestrator:
    def run(self, ctx):
        try:
            baseline = ctx.runtime.evaluate("baseline", ctx.root, "val")
        except BudgetExhausted as exc:
            return ctx.runtime.finish_selected(str(exc), [], None)
        if not baseline["complete"]:
            return ctx.runtime.finish(ctx.runtime.stop_reason() or "baseline_failed", [])
        runtime, initial = ctx.runtime, [ctx.root]
        config = dict(ctx.config)
        versions, history = list(initial), []
        limit, _, iterations = budget(
            config,
            sum(t.split == "train" for t in runtime.tasks),
            sum(t.split == "val" for t in runtime.tasks),
            decode(runtime.config["evaluation_options"]).get("repetitions", 1),
        )
        raw_max = runtime_max_attempts(runtime)
        if raw_max is not None:
            iterations = raw_max if iterations is None else min(iterations, raw_max)
        step, state = runtime.import_round("population", rescore="versions")
        if state:
            versions, history = state["versions"], state["history"]
        inherited = runtime.inherited_metric_calls()
        reason = "metric_budget"
        rounds = runtime.rounds("population", step, limit=iterations)
        for step in rounds:
            attempt = f"attempt-{step}"
            event = runtime.terminal(attempt)
            if event is None:
                stop = runtime.stop_reason()
                if stop:
                    reason = stop
                    break
                if not runtime.started(attempt) and inherited + runtime.metric_calls() >= limit:
                    break
                runtime.start(attempt)
                try:
                    self.attempt(runtime, attempt, versions, history, step, config)
                except BudgetExhausted as exc:
                    reason = str(exc)
                    break
                except FAILURES as exc:
                    runtime.fail(attempt, str(exc))
                event = runtime.terminal(attempt)
            runtime.record_experience(event)
            if event["status"] == "admitted":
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
            runtime.commit_round("population", step, dict(versions=versions, history=history), versions)
            step += 1
        else:
            reason = "attempt_limit" if step == iterations else "epoch_limit"
        summaries = runtime.versions(versions)
        metric = runtime.config["primary_metric"]
        definition = runtime.validation_report(initial[0])["conditions"]["metrics"][metric]
        sign = 1 if definition["direction"] == "maximize" else -1
        best = max(summaries, key=lambda v: sign * v.val_score)
        runtime.promote(best.snapshot_id, key="population:promotion")
        runtime.record(
            "population:finished",
            dict(
                population=[dict(snapshot_id=v.snapshot_id, score=v.val_score, per_task=v.per_task) for v in summaries],
                selected_version=best.snapshot_id,
                metric_calls=inherited + runtime.metric_calls(),
                reason=reason,
            ),
        )
        finished = runtime.load_record("population:finished")
        return runtime.finish_selected(
            reason,
            [best.snapshot_id],
            best.snapshot_id,
            selected_evaluation=runtime.validation_report(best.snapshot_id)["evaluation_id"],
            population=finished["population"],
            metric_calls=finished["metric_calls"],
        )

    @staticmethod
    def attempt(runtime, attempt, versions, history, step, config):
        ctx = runtime.context(attempt)
        seed = runtime_seed(runtime, config)
        ctx = replace(ctx, config=dict(ctx.config, population=json.dumps(dict(config, seed=seed)), seed=seed + step))
        ops = runtime.operators
        choice = runtime.call(
            ops.select,
            key=f"{attempt}:select",
            stage_input=dict(
                attempt=attempt,
                versions=runtime.versions(versions),
                history=tuple(history),
                ctx=ctx,
            ),
        )
        parent = choice.parent_id
        runtime.register_parent(attempt, parent)
        report = runtime.call(
            ops.rollout,
            key=f"{attempt}:rollout",
            stage_input=runtime.rollout_input(attempt, parent, ctx),
        )
        if config["skip_perfect_score"]:
            scores = task_scores(report, runtime.config["primary_metric"])
            if scores and all(score == 1.0 for score in scores.values()):
                runtime.finish_attempt(attempt, "no_change", "perfect_minibatch", parent=parent)
                return
        common = dict(attempt=attempt, parent=parent, ctx=ctx)
        diagnostic_ctx = replace(
            ctx,
            config=dict(
                ctx.config,
                train_inputs=json.dumps({t.task_id: t.public_input for t in runtime.tasks if t.split == "train"}),
            ),
        )
        diagnosis = runtime.call(
            ops.diagnose,
            key=f"{attempt}:diagnose",
            stage_input=dict(common, report=report, ctx=diagnostic_ctx),
        )
        mutation = runtime.call(
            ops.optimize,
            key=f"{attempt}:optimize",
            stage_input=dict(common, diagnosis=diagnosis, history=tuple(history)),
        )
        candidate = mutation["snapshot_id"]
        if candidate is None:
            runtime.finish_attempt(attempt, "no_change", "No actual diff", parent=parent)
            return
        runtime.record_candidate(attempt, parent, mutation, report)
        check = runtime.call(
            ops.filter,
            key=f"{attempt}:filter",
            stage_input=dict(
                common,
                mutation=mutation,
                report=report,
                history=tuple(history),
                comparison_versions=tuple(versions),
            ),
        )
        if not check.accepted:
            runtime.finish_attempt(attempt, "rejected_filter", check.reason, parent=parent, candidate=candidate)
            return
        child_report, parent_report = runtime.gate_reports(
            attempt, parent, candidate, parent_report=runtime.validation_report(parent)
        )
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
            admission=True,
        )


Orchestrator = PopulationOrchestrator
