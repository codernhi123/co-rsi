# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Population search policy composed from managed operator calls."""

import json

from corsi.contracts.models import (
    AttemptStatus,
    AttemptSummary,
    DiagnoseInput,
    FilterInput,
    GateInput,
    RolloutInput,
    RolloutPlan,
    SelectInput,
    Stage,
)
from corsi.kernel.batching import FAILURES
from corsi.kernel.dispatch.worker import decode, encode
from corsi.kernel.evaluation.facts import task_scores
from corsi.kernel.runtime import operator_class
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


def _filter_requires_candidate_report(spec) -> bool:
    if isinstance(spec, list):
        return any(_filter_requires_candidate_report(item) for item in spec)
    if spec is None:
        return False
    if isinstance(spec, dict):
        cls = operator_class(spec) if "module" in spec and "name" in spec else None
        return bool(getattr(cls, "requires_candidate_report", False))
    return bool(getattr(spec, "requires_candidate_report", False))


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
        seed = runtime_seed(runtime, config)
        op_cfg = dict(population=json.dumps(dict(config, seed=seed)), seed=seed + step, step=step)
        choice = runtime.compute(
            f"{attempt}:select",
            runtime.operator_spec("select"),
            request=SelectInput(
                step=step,
                versions=runtime.versions(versions),
                history=tuple(history),
            ),
            slot="select",
            role="select",
            config_override=op_cfg,
        )
        parent = choice.parent_id
        runtime.register_parent(attempt, parent)
        plan = runtime.compute(
            f"{attempt}:rollout",
            runtime.operator_spec("rollout"),
            request=RolloutInput(parent_id=parent),
            target_snapshot_id=parent,
            slot="rollout",
            role="rollout",
            config_override=op_cfg,
        )
        if isinstance(plan, RolloutPlan):
            report = runtime.rollout(f"{attempt}:train", parent, plan=plan, attempt=attempt).report
        else:
            report = plan
        if config["skip_perfect_score"]:
            scores = task_scores(report, runtime.config["primary_metric"])
            if scores and all(score == 1.0 for score in scores.values()):
                runtime.finish_attempt(attempt, "no_change", "perfect_minibatch", parent=parent)
                return
        diag_cfg = dict(
            op_cfg,
            train_inputs=json.dumps({t.task_id: t.public_input for t in runtime.tasks if t.split == "train"}),
        )
        diagnosis = runtime.compute(
            f"{attempt}:diagnose",
            runtime.operator_spec("diagnose"),
            request=DiagnoseInput(parent=runtime.view(parent), rollout=report),
            target_snapshot_id=parent,
            slot="diagnose",
            role="diagnose",
            config_override=diag_cfg,
        )
        cand_snap, _receipt = runtime.edit(
            f"{attempt}:optimize",
            parent,
            runtime.operator_spec("optimize"),
            request=diagnosis,
            origin_parent_id=parent,
            slot="optimize",
            config_override=op_cfg,
        )
        candidate = cand_snap.snapshot_id if cand_snap.snapshot_id != parent else None
        if candidate is None:
            runtime.finish_attempt(attempt, "no_change", "No actual diff", parent=parent)
            return
        diff_obj = runtime.state.diff(candidate, against=parent)
        mutation = {"snapshot_id": candidate, "diff": encode(diff_obj.files)}
        runtime.record_candidate(attempt, parent, mutation, report)
        filter_spec = runtime.operator_spec("filter")
        parent_view = runtime.view(parent)
        cand_view = runtime.view(candidate)
        candidate_report = None
        if _filter_requires_candidate_report(filter_spec):
            from corsi.orchestration.capabilities import prepare_filter_probe

            diag_ctx = runtime.context(attempt)
            probe_data = prepare_filter_probe(
                runtime,
                attempt,
                candidate,
                filter_spec,
                parent_view,
                cand_view,
                diff_obj,
                report,
                diag_ctx,
                config_override=op_cfg,
                probe_key=f"{attempt}:probe:minibatch",
                comparison_snapshot_ids=tuple(versions),
            )
            candidate_report = probe_data.get("candidate_report")
        check = runtime.compute(
            f"{attempt}:filter",
            filter_spec,
            request=FilterInput(
                parent=parent_view,
                candidate=cand_view,
                diff=diff_obj.files,
                rollout=report,
                candidate_report=candidate_report,
                comparison_snapshot_ids=tuple(versions),
            ),
            target_snapshot_id=candidate,
            slot="filter",
            role="filter",
            config_override=op_cfg,
        )
        if not check.accepted:
            runtime.finish_attempt(attempt, "rejected_filter", check.reason, parent=parent, candidate=candidate)
            return
        child_report, parent_report = runtime.gate_reports(
            attempt, parent, candidate, parent_report=runtime.validation_report(parent)
        )
        decision = runtime.compute(
            f"{attempt}:gate",
            runtime.operator_spec("gate"),
            request=GateInput(candidate_val=child_report, parent_val=parent_report),
            target_snapshot_id=candidate,
            slot="gate",
            role="gate",
            config_override=op_cfg,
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
