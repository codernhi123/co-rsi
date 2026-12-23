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
from dataclasses import replace
from statistics import mean

from corsi.algorithm.evo_harness.config import normalize_config, prepare, validate_scope
from corsi.kernel.batching import FAILURES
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

    context = replace(
        runtime.context(attempt, baseline=rollout if config["mode"] == "online" else None),
        inputs={
            "evo_harness": config,
            "train_inputs": train_inputs,
            "step": step,
        },
    )
    common = dict(attempt=attempt, parent=current, ctx=context)

    try:
        diagnosis = runtime.call(
            runtime.operators.diagnose,
            key=f"{attempt}:diagnose",
            stage_input=dict(common, report=rollout),
        )
        mutation = runtime.call(
            runtime.operators.optimize,
            key=f"{attempt}:optimize",
            stage_input=dict(common, diagnosis=diagnosis, history=()),
        )
        candidate = mutation["snapshot_id"]
        if candidate is None:
            runtime.finish_attempt(attempt, "no_change", "No Evo-Harness skill updates", parent=current)
            runtime.record(key, {"current_version": current, "batch_scores": batch_scores})
            return current, batch_scores

        runtime.record_candidate(attempt, current, mutation, rollout)
        check = runtime.call(
            runtime.operators.filter,
            key=f"{attempt}:filter",
            stage_input=dict(common, mutation=mutation, report=rollout, history=()),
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
        extra = {"evo_harness_mode": config["mode"]}
        if not offline:
            streamed = state["streamed"]
            extra["online_score"] = mean(streamed) if streamed else None
            extra["online_tasks"] = len(streamed)
        return runtime.finish_selected(
            reason,
            [selected],
            selected,
            selected_evaluation=selected_eval,
            **extra,
        )


Orchestrator = EvoHarnessOrchestrator
