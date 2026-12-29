# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Evo-Harness batch context-to-harness skill compilation orchestrator.

Paper:
    Evo-Harness: Context-to-Harness Skill Compilation for Self-Evolving Agents
    (Wei et al., 2026, arXiv:2608.15071v2)

Reference repository:
    URL: https://github.com/A-EVO-Lab/a-evolve/tree/release/evo-harness
    Version: branch ``release/evo-harness``
    Core reference files:
        - ``evo_harness/tau_bench.py``
        - ``evo_harness/terminal_bench.py``
        - ``evo_harness/cl_bench.py``
"""

from __future__ import annotations

import random
from statistics import mean

from corsi.algorithm.evo_harness.config import normalize_config, prepare, validate_scope
from corsi.contracts.models import DiagnoseInput, EditTask, FilterInput
from corsi.kernel.batching import FAILURES
from corsi.kernel.dispatch.worker import encode
from corsi.orchestration.context import runtime_max_attempts, runtime_seed
from corsi.substrate.metering.llm_meter import BudgetExhausted

__all__ = ["EvoHarnessOrchestrator", "Orchestrator", "normalize_config", "prepare", "validate_scope"]
configurable_operators = ("diagnose", "optimize", "filter")
RETIRES_ORCHESTRATOR_SEED = True


def _better(runtime, candidate_report: dict, incumbent_report: dict) -> bool:
    metric = runtime.config["primary_metric"]
    cand = candidate_report["metrics"][metric]
    inc = incumbent_report["metrics"][metric]
    direction = candidate_report["conditions"]["metrics"][metric]["direction"]
    return cand > inc if direction == "maximize" else cand < inc


def _batch_step(runtime, config: dict, step: int, current: str, batch_ids: tuple[str, ...]) -> tuple[str, list[float]]:
    key = f"evo_harness:step:{step}"
    saved = runtime.load_record(key)
    if saved is not None:
        return saved["current_version"], list(saved["batch_scores"])

    attempt = f"attempt-{step}"
    runtime.start(attempt, parent=current)
    metric = runtime.config["primary_metric"]
    train_inputs = {task.task_id: task.public_input for task in runtime.tasks if task.split == "train"}

    try:
        rollout = runtime.evaluate(f"{attempt}:train", current, "train", attempt, batch_ids)
    except FAILURES as exc:
        runtime.fail(attempt, str(exc))
        runtime.record(key, {"current_version": current, "batch_scores": []})
        return current, []

    batch_scores = [
        item["scores"][metric]
        for item in rollout["items"]
        if item.get("status") == "graded" and isinstance((item.get("scores") or {}).get(metric), (int, float))
    ]

    stage_notes = {
        "evo_harness": config,
        "step": step,
    }

    try:
        diagnosis = runtime.compute(
            f"{attempt}:diagnose",
            runtime.operator_spec("diagnose"),
            request=DiagnoseInput(
                parent=runtime.view(current),
                rollout=rollout,
                train_inputs=train_inputs,
                stage_notes=stage_notes,
            ),
            slot="diagnose",
            role="diagnose",
        )
        new_snap, receipt = runtime.edit(
            f"{attempt}:optimize",
            current,
            runtime.operator_spec("optimize"),
            request=EditTask(
                instruction=diagnosis.summary,
                stage_notes=stage_notes,
            ),
            origin_parent_id=current,
            slot="optimize",
        )
        candidate = new_snap.snapshot_id
        if candidate == current and not receipt.tool_artifacts:
            runtime.finish_attempt(attempt, "no_change", "No Evo-Harness skill updates", parent=current)
            runtime.record(key, {"current_version": current, "batch_scores": batch_scores})
            return current, batch_scores

        diff_obj = runtime.state.diff(candidate, against=current)
        mutation = dict(snapshot_id=candidate, diff=encode(diff_obj.files))
        runtime.record_candidate(attempt, current, mutation, rollout)
        check = runtime.compute(
            f"{attempt}:filter",
            runtime.operator_spec("filter"),
            request=FilterInput(
                parent=runtime.view(current),
                candidate=runtime.view(candidate),
                diff=diff_obj,
                rollout=rollout,
            ),
            target_snapshot_id=candidate,
            slot="filter",
            role="filter",
        )
        if not check.accepted:
            runtime.finish_attempt(attempt, "rejected_filter", check.reason, parent=current, candidate=candidate)
            runtime.record(key, {"current_version": current, "batch_scores": batch_scores})
            return current, batch_scores

        runtime.retain_update(attempt, current, candidate, "Evo-Harness batch skill compilation")
        runtime.activate(candidate, key=f"{attempt}:activate")
        runtime.checkpoint("evo_harness:activated")
        runtime.record(key, {"current_version": candidate, "batch_scores": batch_scores})
        return candidate, batch_scores
    except FAILURES as exc:
        runtime.fail(attempt, str(exc))
        runtime.record(key, {"current_version": current, "batch_scores": batch_scores})
        return current, batch_scores


class EvoHarnessOrchestrator:
    """Sequential batch skill compilation with optional offline Validation selection."""

    @staticmethod
    def run(ctx):
        runtime, config, root = ctx.runtime, dict(ctx.config), ctx.root
        train_ids = [task.task_id for task in runtime.tasks if task.split == "train"]
        if not train_ids:
            raise ValueError("Evo-Harness requires nonempty Train tasks")
        offline = config["mode"] == "offline"
        if offline and not any(task.split == "val" for task in runtime.tasks):
            raise ValueError("Offline Evo-Harness requires nonempty Validation tasks")

        best, best_validation, validated = root, None, None
        if offline:
            baseline = runtime.evaluate("baseline", root, "val")
            if not baseline["complete"]:
                return runtime.finish_selected(runtime.stop_reason() or "baseline_failed", [], None)
            best_validation = baseline["evaluation_id"]
            validated = root

        start, imported = runtime.import_round("evo_harness")
        if imported:
            state = dict(imported)
        else:
            state = {
                "current": root,
                "best": best,
                "best_validation": best_validation,
                "validated": validated,
                "streamed": [],
            }

        batches_per_epoch = (len(train_ids) + config["batch_size"] - 1) // config["batch_size"]
        total_steps = batches_per_epoch * config["num_epochs"]
        cap = runtime_max_attempts(runtime)
        if cap is not None:
            total_steps = min(total_steps, cap)

        reason = "stream_finished"
        for step in runtime.rounds("evo_harness", start, limit=total_steps):
            stop = runtime.stop_reason()
            if stop and not runtime.started(f"attempt-{step}"):
                reason = stop
                break

            epoch, offset = divmod(step, batches_per_epoch)
            ordered = list(train_ids)
            if config["shuffle"]:
                random.Random(runtime_seed(runtime, config) + epoch * 1000).shuffle(ordered)
            batch_start = offset * config["batch_size"]
            batch_end = (offset + 1) * config["batch_size"]
            batch_ids = tuple(ordered[batch_start:batch_end])

            try:
                current, scores = _batch_step(runtime, config, step, state["current"], batch_ids)
                state = dict(state, current=current, streamed=list(state["streamed"]) + list(scores))
                if offline and (step + 1) % config["eval_steps"] == 0 and state["validated"] != current:
                    val_report = runtime.evaluate(f"evo_harness:validation:{step}", current, "val")
                    state["validated"] = current
                    if val_report["complete"]:
                        best_report = runtime.evaluation_report(state["best_validation"])
                        if _better(runtime, val_report, best_report):
                            state["best"] = current
                            state["best_validation"] = val_report["evaluation_id"]
                runtime.commit_round("evo_harness", step, state, [state["current"], state["best"]])
            except BudgetExhausted as exc:
                state["current"] = runtime.version_state()["current_version"]
                reason = str(exc)
                break

        if offline and state["validated"] != state["current"] and runtime.stop_reason() is None:
            try:
                final_val = runtime.evaluate("evo_harness:final-validation", state["current"], "val")
                state["validated"] = state["current"]
                if final_val["complete"]:
                    best_report = runtime.evaluation_report(state["best_validation"])
                    if _better(runtime, final_val, best_report):
                        state["best"] = state["current"]
                        state["best_validation"] = final_val["evaluation_id"]
            except BudgetExhausted as exc:
                reason = str(exc)

        if reason == "stream_finished" and runtime.stop_reason() == "deadline":
            reason = "deadline"

        selected = state["best"] if offline else state["current"]
        selected_eval = state["best_validation"] if offline else None
        runtime.promote(selected, key="evo_harness:promotion")
        finish_kwargs = {"evo_harness_mode": config["mode"]}
        if not offline:
            streamed = state["streamed"]
            finish_kwargs["online_score"] = mean(streamed) if streamed else None
            finish_kwargs["online_tasks"] = len(streamed)
        return runtime.finish_selected(
            reason,
            [selected],
            selected,
            selected_evaluation=selected_eval,
            **finish_kwargs,
        )


Orchestrator = EvoHarnessOrchestrator
