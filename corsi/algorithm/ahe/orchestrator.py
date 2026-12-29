# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AHE flow: retain evaluated edits and carry attribution into the next step."""

import json
from dataclasses import replace

from corsi.contracts.models import (
    ArtifactRef,
    DiagnoseInput,
    FilterInput,
    GateInput,
    RolloutInput,
    RolloutPlan,
    TrainTask,
)
from corsi.kernel.batching import FAILURES
from corsi.kernel.dispatch.worker import ExecutionFailed, decode, encode
from corsi.kernel.evaluation.managed import construct
from corsi.kernel.runtime import operator_class
from corsi.substrate.metering.llm_meter import BudgetExhausted

from .config import normalize_ahe as normalize_config
from .config import prepare, validate_recipe
from .operators.filter.ahe_manifest_filter import check_manifest_paths

__all__ = ["Orchestrator", "normalize_config", "prepare", "validate_recipe"]


def _filter_inputs(inputs):
    manifest = inputs["manifest"]
    rows = manifest.get("changes") if isinstance(manifest, dict) else None
    paths = None
    if isinstance(rows, list):
        paths = [row.get("path") if isinstance(row, dict) else None for row in rows]
    return {"declared_paths": paths}


def _rollback(runtime, config, parent, paths):
    files = runtime.view(parent).files
    limit = max(1, config["max_evidence_chars"] // len(paths))
    result = {}
    for path in paths:
        content = files.get(path)
        try:
            text = content.decode("utf-8")[:limit] if content is not None else None
        except UnicodeDecodeError:
            text = None
        result[path] = dict(existed=content is not None, content=text)
    return result


def _filter_requires_candidate_report(spec) -> bool:
    if isinstance(spec, list):
        return any(_filter_requires_candidate_report(item) for item in spec)
    if spec is None:
        return False
    if isinstance(spec, dict):
        cls = operator_class(spec) if "module" in spec and "name" in spec else None
        return bool(getattr(cls, "requires_candidate_report", False))
    return bool(getattr(spec, "requires_candidate_report", False))


def _filter_probe_task_ids(spec, parent_view, candidate_view, rollout) -> tuple[str, ...]:
    items = spec if isinstance(spec, list) else [spec]
    task_ids: list[str] = []
    for item in items:
        if item is None:
            continue
        if isinstance(item, dict):
            if "module" not in item or "name" not in item:
                continue
            op = construct(dict(item))
        else:
            op = item
        if not getattr(op, "requires_candidate_report", False):
            continue
        probe_fn = getattr(op, "probe_task_ids", None)
        if callable(probe_fn):
            found = probe_fn(parent_view, candidate_view, rollout)
        else:
            found = tuple(sorted(task[0] for task in rollout["conditions"]["tasks"]))
        for tid in found:
            if tid not in task_ids:
                task_ids.append(tid)
    return tuple(task_ids)


def _step(runtime, config, step, current, report, previous, declined, versions):
    key, attempt = f"ahe:step:{step}", f"attempt-{step}"
    saved = runtime.load_record(key)
    if saved is not None:
        current = saved["current_version"]
        # Reuse the evaluation ID; the evaluator loads its durable result.
        report = runtime.evaluation_report(saved["evaluation_id"])
        return current, report, saved["previous"], saved["declined"]
    runtime.start(attempt, parent=current)
    metric = runtime.config["primary_metric"]
    op_cfg = dict(
        run_id=runtime.run_id,
        step=step,
        seed=runtime.config["run_seed"] + step,
        primary_metric=metric,
        ahe=json.dumps(config, sort_keys=True),
    )
    tasks = tuple(TrainTask(t.task_id, json.dumps(t.public_input)) for t in runtime.tasks if t.split == "train")
    plan = runtime.compute(
        f"{attempt}:rollout",
        runtime.operator_spec("rollout"),
        request=RolloutInput(parent_id=current, tasks=tasks, cached_results=()),
        target_snapshot_id=current,
        slot="rollout",
        role="rollout",
        config_override=op_cfg,
    )
    if isinstance(plan, RolloutPlan):
        can_reuse = (
            isinstance(report, dict)
            and report.get("complete")
            and report.get("snapshot_id") == current
        )
        if can_reuse and {t[0] for t in report["conditions"]["tasks"]} == set(plan.task_ids):
            eff_plan = replace(plan, reuse_result_id=report.get("evaluation_id"))
        else:
            eff_plan = plan
        report = runtime.rollout(f"{attempt}:train", current, plan=eff_plan, attempt=attempt).report
    else:
        report = plan
    if {t[0] for t in report["conditions"]["tasks"]} != {t.task_id for t in tasks}:
        raise ValueError("AHE requires full Train rollouts")
    train_inputs = {t.task_id: t.public_input for t in runtime.tasks if t.split == "train"}
    stage_notes = dict(
        declined_edits=declined,
        rollback_sources={} if previous is None else previous["rollback_sources"],
    )
    if previous is not None:
        stage_notes["previous_manifest"] = ArtifactRef(previous["optimize_call"], "ahe-manifest")
        stage_notes["previous_attribution"] = ArtifactRef(previous["gate_call"], "ahe-attribution")
    diagnosis = runtime.compute(
        f"{attempt}:diagnose",
        runtime.operator_spec("diagnose"),
        request=DiagnoseInput(
            parent=runtime.view(current),
            rollout=report,
            train_inputs=train_inputs,
            stage_notes=stage_notes,
        ),
        target_snapshot_id=current,
        slot="diagnose",
        role="diagnose",
        config_override=op_cfg,
    )
    try:
        cand_snap, _receipt = runtime.edit(
            f"{attempt}:optimize",
            current,
            runtime.operator_spec("optimize"),
            request=diagnosis,
            origin_parent_id=current,
            slot="optimize",
            config_override=op_cfg,
        )
    except (ExecutionFailed, TimeoutError) as exc:
        if isinstance(exc, ExecutionFailed) and not exc.timed_out:
            raise
        runtime.fail(attempt, str(exc))
        declined = (declined + [dict(step=step, problem="Mutation timed out")])[-4:]
        runtime.record(
            key,
            dict(
                current_version=current,
                evaluation_id=report["evaluation_id"],
                previous=previous,
                declined=declined,
            ),
        )
        return current, report, previous, declined
    candidate = cand_snap.snapshot_id if cand_snap.snapshot_id != current else None
    if candidate is None:
        decline = dict(runtime.artifact(f"{attempt}:optimize", "ahe-declined") or {"problem": "No actual diff"})
        reason = decline.pop("attempt_reason", decline["problem"])
        runtime.finish_attempt(
            attempt,
            "no_change",
            reason,
            parent=current,
            parent_train_evaluation=report["evaluation_id"],
        )
        declined = (declined + [dict(step=step, **decline)])[-4:]
    else:
        prediction = ArtifactRef(f"{attempt}:optimize", "ahe-manifest")
        diff_obj = runtime.state.diff(candidate, against=current)
        manifest = runtime.artifact(prediction.call_key, prediction.name, required=True)
        declared_paths = _filter_inputs({"manifest": manifest})["declared_paths"]
        mutation = {"snapshot_id": candidate, "diff": encode(diff_obj.files)}
        runtime.record_candidate(attempt, current, mutation, report)
        parent_view = runtime.view(current)
        candidate_view = runtime.view(candidate)
        filter_spec = runtime.operator_spec("filter")
        candidate_report = None
        if check_manifest_paths(declared_paths, diff_obj.files).accepted and _filter_requires_candidate_report(
            filter_spec
        ):
            probe_ids = _filter_probe_task_ids(filter_spec, parent_view, candidate_view, report)
            if probe_ids:
                candidate_report = runtime.evaluate(
                    f"{attempt}:probe:filter", candidate, "train", attempt, probe_ids
                )
        check = runtime.compute(
            f"{attempt}:filter",
            filter_spec,
            request=FilterInput(
                parent=parent_view,
                candidate=candidate_view,
                diff=diff_obj.files,
                rollout=report,
                candidate_report=candidate_report,
                declared_paths=tuple(declared_paths) if isinstance(declared_paths, list) else None,
                comparison_snapshot_ids=tuple(versions),
                stage_notes={"manifest": prediction},
            ),
            target_snapshot_id=candidate,
            slot="filter",
            role="filter",
            config_override=op_cfg,
        )
        if check.accepted:
            # Even a custom Filter must leave valid paths for AHE attribution.
            check = check_manifest_paths(declared_paths, decode(mutation["diff"]))
        if check.accepted:
            child = runtime.evaluate(f"{attempt}:candidate-train", candidate, "train", attempt)
            if not child["complete"] or not report["complete"] or child["conditions"] != report["conditions"]:
                raise ValueError("AHE requires complete comparable full Train evaluations")
            gate_call = f"{attempt}:gate"
            decision = runtime.compute(
                gate_call,
                runtime.operator_spec("gate"),
                request=GateInput(
                    candidate_val=child,
                    parent_val=report,
                    full_feedback=True,
                    stage_notes={"manifest": prediction},
                ),
                target_snapshot_id=candidate,
                slot="gate",
                role="gate",
                config_override=op_cfg,
            )
            if not decision.accepted:
                raise ValueError("AHE attribution must retain every evaluated edit")
            previous = dict(
                optimize_call=prediction.call_key,
                gate_call=gate_call,
                rollback_sources=_rollback(runtime, config, current, declared_paths),
            )
            runtime.retain_update(
                attempt,
                current,
                candidate,
                decision.reason,
                reports=(report, child),
                decision=decision,
            )
            runtime.activate(candidate, key=f"{attempt}:activate")
            runtime.checkpoint("ahe:activated")
            current, report = candidate, child
        else:
            runtime.finish_attempt(
                attempt,
                "rejected_filter",
                check.reason,
                parent=current,
                candidate=candidate,
            )
            declined = (declined + [dict(step=step, problem=check.reason)])[-4:]
    runtime.record(
        key,
        dict(
            current_version=current,
            evaluation_id=report["evaluation_id"],
            previous=previous,
            declined=declined,
        ),
    )
    return current, report, previous, declined


def _select_on_validation(runtime, versions, metric):
    key = "ahe:validation-selection"
    saved = runtime.load_record(key)
    if saved is not None:
        return saved["selected_version"]
    root = versions[0]
    baseline = runtime.evaluate("ahe:validation:root", root, "val")
    if not baseline["complete"]:
        raise ValueError("AHE final selection requires complete initial Validation results")
    conditions = baseline["conditions"]
    sign = 1 if conditions["metrics"][metric]["direction"] == "maximize" else -1
    rows = [dict(snapshot_id=root, evaluation_id=baseline["evaluation_id"], score=baseline["metrics"][metric])]
    excluded = []
    for snapshot_id in versions[1:]:
        report = runtime.evaluate(f"ahe:validation:{snapshot_id}", snapshot_id, "val")
        if report["conditions"] != conditions:
            raise ValueError("AHE final selection requires comparable Validation results")
        if not report["complete"]:
            if runtime.stop_reason():
                raise ValueError("AHE Validation selection stopped before comparing all versions")
            excluded.append(dict(snapshot_id=snapshot_id, evaluation_id=report["evaluation_id"]))
            continue
        rows.append(
            dict(snapshot_id=snapshot_id, evaluation_id=report["evaluation_id"], score=report["metrics"][metric])
        )
    ranking = sorted(rows, key=lambda row: -sign * row["score"])
    selected = ranking[0]["snapshot_id"]
    runtime.record(key, dict(metric=metric, ranking=ranking, incomplete=excluded, selected_version=selected))
    return selected


class AHEOrchestrator:
    supports_validation_recovery = True

    @staticmethod
    def run(ctx):
        runtime, config, root = ctx.runtime, dict(ctx.config), ctx.root
        report = runtime.evaluate("ahe:baseline", root, "train")
        if not report["complete"]:
            raise ValueError("AHE baseline requires complete full Train results")
        current, previous, declined = root, None, []
        versions = [root]
        metric = runtime.config["primary_metric"]
        direction = report["conditions"]["metrics"][metric]["direction"]
        sign = 1 if direction == "maximize" else -1
        best, best_score = root, sign * report["metrics"][metric]
        start, state = runtime.import_round("ahe")
        if state:
            current, previous, declined = state["current"], state["previous"], state["declined"]
            best, best_score = state["best"], state["best_score"]
            report = runtime.evaluation_report(state["report"])
            versions = list(state.get("comparison_versions", dict.fromkeys((root, current))))
        target = sign * config["target_score"]
        reason = "target_score" if sign * report["metrics"][metric] >= target else "max_steps"
        rounds_iter = (
            runtime.rounds("ahe", start, limit="run")
            if reason == "max_steps"
            else ()
        )
        for step in rounds_iter:
            stop = runtime.stop_reason()
            if stop:
                reason = stop
                break
            try:
                current, report, previous, declined = _step(
                    runtime, config, step, current, report, previous, declined, versions
                )
                if current not in versions:
                    versions.append(current)
                score = sign * report["metrics"][metric]
                if score > best_score:
                    best, best_score = current, score
                evidence = {}
                if previous is not None:
                    for field, name in (("optimize_call", "ahe-manifest"), ("gate_call", "ahe-attribution")):
                        call = previous[field]
                        evidence[f"{call}/{name}"] = runtime.checkpoint_artifact(call, name)
                runtime.commit_round(
                    "ahe",
                    step,
                    dict(
                        current=current,
                        previous=previous,
                        declined=declined,
                        best=best,
                        best_score=best_score,
                        report=report["evaluation_id"],
                        evidence=evidence,
                        comparison_versions=versions,
                    ),
                    versions,
                    baseline="ahe:baseline",
                )
                if score >= target:
                    reason = "target_score"
                    break
            except BudgetExhausted as exc:
                current = runtime.version_state()["current_version"]
                reason = str(exc)
                break
            except FAILURES as exc:
                runtime.fail(f"attempt-{step}", str(exc))
                if isinstance(exc, ExecutionFailed) and exc.timed_out and runtime.stop_reason() == "deadline":
                    reason = "deadline"
                    break
                raise
        if reason == "max_steps" and runtime.stop_reason() == "deadline":
            reason = "deadline"
        if config.get("select_on_validation"):
            if reason not in ("max_steps", "target_score"):
                return runtime.finish_selected(reason, versions, None)
            selected = _select_on_validation(runtime, versions, metric)
            runtime.promote(selected, key="ahe:promotion")
            return runtime.finish_selected(reason, versions, selected)
        current = runtime.version_state()["current_version"]
        selected = best if reason == "deadline" else current
        runtime.promote(selected, key="ahe:promotion")
        return runtime.finish_selected(reason, [selected], selected)


Orchestrator = AHEOrchestrator

configurable_operators = ("rollout", "diagnose", "optimize", "filter")
fixed_operators = {"gate": {"use": "ahe_attribution_gate"}}


def derive_operator_defaults(scope, operators):
    if not isinstance(operators, dict):
        return
    binding = operators.get("optimize")
    if not isinstance(binding, dict):
        return
    if binding.get("use") in ("ahe_agentic_mutator", "ahe_liteagent_mutator") or (
        binding.get("module"),
        binding.get("name"),
    ) in {
        ("corsi.algorithm.ahe.operators.optimize.ahe_agentic_mutator", "AHEAgenticMutator"),
        ("corsi.algorithm.ahe.operators.optimize.ahe_liteagent_mutator", "AHELiteAgentMutator"),
    }:
        cfg = dict(binding.get("config") or {})
        if "optimization_object" not in cfg:
            cfg["optimization_object"] = {"kind": "harness"}
            operators["optimize"] = dict(binding, config=cfg)
