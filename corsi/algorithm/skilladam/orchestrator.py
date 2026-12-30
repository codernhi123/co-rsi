# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SkillAdam adaptive skill evolution orchestrator.

Paper:
    SkillAdam: Adaptive Skill Optimization via Variance-Driven Edit Budgets and Momentum
    (arXiv:2609.08944)

Reference repository:
    URL: https://github.com/ruc-datalab/SkillAdam
    Version: commit ``b6c9640f7a9e0d5e3a500c25bc4e6369eeca78f1``
    Core reference files:
        - ``skilladam/methods/skilladam.py``
        - ``skilladam/methods/skilladam_prompts.py``
        - ``skilladam/core/feedback_loop.py``
        - ``skilladam/core/edit_budget.py``
        - ``skilladam/core/momentum.py``
        - ``skilladam/core/diff_apply.py``
        - ``skilladam/core/stage0.py``
        - ``skilladam/core/trajectory_condenser.py``
"""

from __future__ import annotations

import json
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from corsi.algorithm.skilladam.config import normalize_config, prepare, validate_scope
from corsi.algorithm.skilladam.momentum import MomentumTracker
from corsi.algorithm.skilladam.policy import budget, validate_metrics, verdict
from corsi.algorithm.skilladam.trajectory import condense_train_trajectories
from corsi.contracts.models import DiagnoseInput, EditTask, FileAccess
from corsi.contracts.validation import InvalidEvaluationResult
from corsi.kernel.dispatch.worker import encode
from corsi.orchestration.context import runtime_seed
from corsi.substrate.metering.llm_meter import BudgetExhausted
from corsi.substrate.storage.scope_guard import ScopeGuard

__all__ = ["Orchestrator", "SkillAdamOrchestrator", "normalize_config", "prepare", "validate_scope"]
configurable_operators = ("diagnose", "optimize")
fixed_operators = {}
RETIRES_ORCHESTRATOR_SEED = True


@dataclass(frozen=True)
class _IterationBatch:
    train_ids: tuple[str, ...]
    val_ids: tuple[str, ...]


@dataclass(frozen=True)
class _RunContext:
    runtime: Any
    config: dict[str, Any]
    root: str
    skill_path: str
    baseline_val: dict[str, Any]
    primary_metric: str
    direction: str
    public_inputs: dict[str, Any]
    vendor_prompt: str


def _metric_direction(report: Mapping[str, Any], metric: str) -> str:
    conditions = report.get("conditions")
    if isinstance(conditions, Mapping):
        metrics = conditions.get("metrics")
        if isinstance(metrics, Mapping):
            meta = metrics.get(metric)
            if isinstance(meta, Mapping) and meta.get("direction") in ("maximize", "minimize"):
                return str(meta.get("direction"))
    return "maximize"


def _resolve_skill_path(runtime, root: str, *, allow_empty: bool) -> str:
    files = runtime.view(root).files
    guard = ScopeGuard(runtime.scope_spec)
    editable = [path for path in sorted(files) if guard.resolve(path) == FileAccess.EDITABLE]
    paths = [path for path in editable if path.startswith("skills/") and PurePosixPath(path).name == "SKILL.md"]
    if len(paths) != 1:
        raise ValueError("SkillAdam requires exactly one editable skills/**/SKILL.md file")
    content = files.get(paths[0], b"").decode("utf-8")
    if not allow_empty and not content.strip():
        raise ValueError("SkillAdam requires a nonempty UTF-8 skills/**/SKILL.md when stage0_enabled=false")
    return paths[0]


def _resolve_vendor_prompt(runtime, root: str, config: Mapping[str, Any]) -> str:
    files = runtime.view(root).files
    for candidate_path in ("prompts/system.md", "prompts/agent.md"):
        raw = files.get(candidate_path)
        if isinstance(raw, (bytes, bytearray)):
            try:
                decoded = bytes(raw).decode("utf-8").strip()
            except UnicodeDecodeError:
                decoded = ""
            if decoded:
                return decoded
    return str(config["vendor_prompt"])


def _build_batches(
    train_ids: Sequence[str],
    config: Mapping[str, Any],
    *,
    seed: int,
    max_steps: int,
) -> list[_IterationBatch]:
    pool = list(train_ids)
    rng = random.Random(seed)
    if config["shuffle_optimization_pool"]:
        rng.shuffle(pool)

    train_size = int(config["batch_size"])
    val_mode = str(config["validation_mode"])
    val_size = int(config["validation_batch_size"])
    strategy = str(config["sampling_strategy"])
    include_partial = bool(config["include_partial_final_batch"])
    batches: list[_IterationBatch] = []

    if strategy == "random":
        needed = train_size if val_mode == "same_batch" else (train_size + val_size)
        if len(pool) < needed:
            return []
        for _ in range(max_steps):
            chosen = rng.sample(pool, needed)
            tr = tuple(chosen[:train_size])
            val_end = train_size + val_size
            va = tr if val_mode == "same_batch" else tuple(chosen[train_size:val_end])
            batches.append(_IterationBatch(train_ids=tr, val_ids=va))
        return batches

    # Sequential slicing
    if val_mode == "same_batch":
        cursor = 0
        while cursor < len(pool) and len(batches) < max_steps:
            chunk_end = cursor + train_size
            chunk = tuple(pool[cursor:chunk_end])
            if len(chunk) < train_size and not include_partial:
                break
            batches.append(_IterationBatch(train_ids=chunk, val_ids=chunk))
            cursor += train_size
        return batches

    step_span = train_size + val_size
    cursor = 0
    while cursor < len(pool) and len(batches) < max_steps:
        tr_end = cursor + train_size
        va_end = cursor + step_span
        tr = tuple(pool[cursor:tr_end])
        va = tuple(pool[tr_end:va_end])
        if (len(tr) < train_size or len(va) < val_size) and not include_partial:
            break
        if not tr or not va:
            break
        batches.append(_IterationBatch(train_ids=tr, val_ids=va))
        cursor += step_span
    return batches


def _run_stage0_init(run_ctx: _RunContext, train_ids: Sequence[str], seed: int) -> tuple[str, list[str] | None]:
    """Run optional Stage 0 cold-start skill generation on baseline Train trajectories."""
    runtime = run_ctx.runtime
    config = run_ctx.config
    attempt = "attempt-0-stage0"
    rng = random.Random(seed ^ 0x5A01)
    sample_n = min(int(config["stage0_size"]), len(train_ids))
    chosen = rng.sample(list(train_ids), sample_n) if config["shuffle_optimization_pool"] else train_ids[:sample_n]
    stage0_ids = tuple(chosen)

    runtime.start(attempt, parent=run_ctx.root)
    rollout = runtime.evaluate(f"{attempt}:stage0-train", run_ctx.root, "train", attempt, stage0_ids)
    if not rollout.get("complete"):
        raise InvalidEvaluationResult("Incomplete SkillAdam Stage 0 baseline Train rollout")

    trajectories = condense_train_trajectories(
        rollout,
        run_ctx.public_inputs,
        primary_metric=run_ctx.primary_metric,
        direction=run_ctx.direction,
        max_trace_chars=config["max_trace_chars"],
        max_evidence_chars=config["max_evidence_chars"],
    )
    stage0_inputs = {
        "mode": "stage0",
        "path": run_ctx.skill_path,
        "trajectories": trajectories,
        "stage0_attempts": config["stage0_attempts"],
        "stage0_max_words": config["stage0_max_words"],
        "stage0_expected_sections": config["stage0_expected_sections"],
        "vendor_prompt": run_ctx.vendor_prompt,
        "metric_interpretation": config["metric_interpretation"],
        "benchmark_domain_info": config["benchmark_domain_info"],
    }
    new_snap, receipt = runtime.edit(
        f"{attempt}:optimize",
        run_ctx.root,
        runtime.operator_spec("optimize"),
        request=EditTask(focus_paths=(run_ctx.skill_path,), stage_notes=stage0_inputs),
        origin_parent_id=run_ctx.root,
        slot="optimize",
    )
    candidate = new_snap.snapshot_id
    if candidate == run_ctx.root and not receipt.tool_artifacts:
        info = runtime.artifact(f"{attempt}:optimize", "skilladam-stage0", required=False) or {}
        runtime.finish_attempt(attempt, "failed", str(info.get("reason") or "Stage 0 generation failed"))
        return run_ctx.root, None

    diff_obj = runtime.state.diff(candidate, against=run_ctx.root)
    mutation = dict(snapshot_id=candidate, diff=encode(diff_obj.files))
    runtime.record_candidate(attempt, run_ctx.root, mutation, rollout, reference_evaluations=[rollout["evaluation_id"]])
    eval_after = runtime.evaluate(f"{attempt}:stage0-candidate", candidate, "train", attempt, stage0_ids)
    if not eval_after.get("complete"):
        raise InvalidEvaluationResult("Incomplete SkillAdam Stage 0 candidate evaluation")

    before_metrics = rollout.get("metrics") or {}
    after_metrics = eval_after.get("metrics") or {}
    before_score = before_metrics.get(run_ctx.primary_metric)
    after_score = after_metrics.get(run_ctx.primary_metric)
    regressed = False
    if isinstance(before_score, (int, float)) and isinstance(after_score, (int, float)):
        if run_ctx.direction == "minimize":
            regressed = float(after_score) > float(before_score)
        else:
            regressed = float(after_score) < float(before_score)

    if regressed:
        runtime.commit_candidate_decision(
            attempt,
            candidate_id=candidate,
            status="rejected",
            reason=(
                f"SkillAdam Stage 0 candidate regressed on {run_ctx.primary_metric} "
                f"({before_score} -> {after_score})"
            ),
            candidate_evaluations=[eval_after["evaluation_id"]],
            reference_evaluations=[rollout["evaluation_id"]],
        )
        return run_ctx.root, None

    runtime.commit_candidate_decision(
        attempt,
        candidate_id=candidate,
        status="promoted",
        reason="SkillAdam Stage 0 cold-start initial skill",
        candidate_evaluations=[eval_after["evaluation_id"]],
        reference_evaluations=[rollout["evaluation_id"]],
    )
    return candidate, [attempt, eval_after["evaluation_id"]]


def _run_iteration_step(
    run_ctx: _RunContext,
    state: dict[str, Any],
    step: int,
    batch: _IterationBatch,
) -> dict[str, Any]:
    runtime = run_ctx.runtime
    config = run_ctx.config
    attempt = f"attempt-{step}"
    parent = str(state["current"])
    runtime.start(attempt, parent=parent, round_number=step)

    train_report = runtime.evaluate(
        f"{attempt}:parent-train",
        parent,
        "train",
        attempt,
        batch.train_ids,
        accept_completed_on_stop=True,
    )
    if not train_report.get("complete"):
        raise InvalidEvaluationResult("Incomplete SkillAdam parent Train batch")

    trajectories = condense_train_trajectories(
        train_report,
        run_ctx.public_inputs,
        primary_metric=run_ctx.primary_metric,
        direction=run_ctx.direction,
        max_trace_chars=config["max_trace_chars"],
        max_evidence_chars=config["max_evidence_chars"],
    )
    current_budget = budget(float(state["ema"]), config)
    history_window = int(config["optimizer_history_turns"])
    recent_history = list((state.get("optimizer_history") or ())[-history_window:]) if history_window > 0 else []

    proposal_inputs = {
        "mode": "iterate",
        "path": run_ctx.skill_path,
        "memory": state["memory"],
        "budget": current_budget,
        "patch_attempts": config["patch_attempts"],
        "patch_fallback": config["patch_fallback"],
        "trajectories": trajectories,
        "optimizer_history": recent_history,
        "vendor_prompt": run_ctx.vendor_prompt,
        "metric_interpretation": config["metric_interpretation"],
        "failure_types": config["failure_types"],
    }
    new_snap, receipt = runtime.edit(
        f"{attempt}:optimize",
        parent,
        runtime.operator_spec("optimize"),
        request=EditTask(focus_paths=(run_ctx.skill_path,), stage_notes=proposal_inputs),
        origin_parent_id=parent,
        slot="optimize",
    )
    patch_artifact = runtime.artifact(f"{attempt}:optimize", "skilladam-patch", required=True)
    candidate = new_snap.snapshot_id
    no_change = candidate == parent and not receipt.tool_artifacts

    accepted = False
    ema = float(state["ema"])
    gains: dict[str, float] = {}
    selection = state.get("selection")

    if no_change:
        status_kind = "no_change" if patch_artifact.get("patch_mode") == "empty" else "failed"
        reason = str(patch_artifact.get("reason") or "No valid skill patch")
        if status_kind == "no_change":
            runtime.finish_attempt(attempt, "no_change", reason, parent=parent, require_parent_evaluation=False)
        else:
            runtime.finish_attempt(attempt, "failed", reason)
        candidate = None
    else:
        diff_obj = runtime.state.diff(candidate, against=parent)
        mutation = dict(snapshot_id=candidate, diff=encode(diff_obj.files))
        runtime.record_candidate(
            attempt,
            parent,
            mutation,
            train_report,
            reference_evaluations=[train_report["evaluation_id"]],
        )
        if batch.val_ids == batch.train_ids:
            before_gate = train_report
        else:
            before_gate = runtime.evaluate(f"{attempt}:parent-gate", parent, "train", attempt, batch.val_ids)
            if not before_gate.get("complete"):
                raise InvalidEvaluationResult("Incomplete SkillAdam parent disjoint gate batch")

        after_gate = runtime.evaluate(f"{attempt}:candidate-train", candidate, "train", attempt, batch.val_ids)
        if not after_gate.get("complete"):
            raise InvalidEvaluationResult("Incomplete SkillAdam candidate gate batch")

        accepted, ema, gains = verdict(before_gate, after_gate, ema, config)
        runtime.commit_candidate_decision(
            attempt,
            candidate_id=candidate,
            status="promoted" if accepted else "rejected",
            reason=f"SkillAdam paired Train metric changes: {gains}",
            candidate_evaluations=[after_gate["evaluation_id"]],
            reference_evaluations=[before_gate["evaluation_id"]],
        )
        if accepted:
            selection = [attempt, after_gate["evaluation_id"]]

    next_current = candidate if (accepted and candidate is not None) else parent
    history_list = list(state.get("optimizer_history") or ())
    history_list.append(
        {
            "step": step,
            "accepted": accepted,
            "gains": gains,
            "patch_mode": patch_artifact.get("patch_mode", "unknown"),
            "reasoning": str(patch_artifact.get("reasoning") or "")[:600],
        }
    )
    keep_n = max(10, history_window * 2)
    if len(history_list) > keep_n:
        history_list = history_list[-keep_n:]

    state.update(
        current=next_current,
        selection=selection,
        ema=ema,
        failures=0 if accepted else int(state.get("failures", 0)) + 1,
        optimizer_history=history_list,
    )
    # Commit decision checkpoint before Momentum Worker consumes additional budget.
    runtime.record(f"skilladam:round:{step}:decision", state)
    runtime.checkpoint("skilladam:decision")

    current_skill_text = runtime.view(next_current).files.get(run_ctx.skill_path, b"").decode("utf-8")
    memory_inputs = dict(
        proposal_inputs,
        step=step,
        accepted=accepted,
        gains=gains,
        patch=patch_artifact,
        current_skill=current_skill_text,
    )
    memory_report = runtime.compute(
        f"{attempt}:memory",
        runtime.operator_spec("diagnose"),
        request=DiagnoseInput(
            parent=runtime.view(parent),
            rollout=train_report,
            focus_paths=(run_ctx.skill_path,),
            stage_notes=memory_inputs,
        ),
        slot="diagnose",
        role="diagnose",
    )
    state["memory"] = json.loads(memory_report.summary)
    return state


class SkillAdamOrchestrator:
    """Full SkillAdam orchestrator with Stage 0, variance-driven edit budget, and MomentumTracker."""

    @staticmethod
    def run(ctx):
        runtime, config, root = ctx.runtime, dict(ctx.config), ctx.root
        skill_path = _resolve_skill_path(runtime, root, allow_empty=bool(config["stage0_enabled"]))
        baseline = runtime.evaluate("baseline", root, "val")
        if not baseline.get("complete"):
            return runtime.finish_selected(runtime.stop_reason() or "baseline_failed", [], None)
        validate_metrics(baseline["conditions"]["metrics"], config)

        primary_metric = str(config["variance_metric"])
        direction = _metric_direction(baseline, primary_metric)
        train_tasks = [task for task in runtime.tasks if task.split == "train"]
        train_ids = tuple(task.task_id for task in train_tasks)
        public_inputs = {task.task_id: task.public_input for task in train_tasks}
        vendor_prompt = _resolve_vendor_prompt(runtime, root, config)

        run_ctx = _RunContext(
            runtime=runtime,
            config=config,
            root=root,
            skill_path=skill_path,
            baseline_val=baseline,
            primary_metric=primary_metric,
            direction=direction,
            public_inputs=public_inputs,
            vendor_prompt=vendor_prompt,
        )

        base_seed = runtime_seed(runtime, config)
        start, imported = runtime.import_round("skilladam")
        if imported is not None:
            state = dict(imported)
        else:
            saved_init = runtime.load_record("skilladam:init:state")
            if saved_init is not None:
                state = dict(saved_init)
            else:
                initial_snap = root
                initial_selection = None
                stage0_attempted = False
                if config["stage0_enabled"] and runtime.max_attempts != 0:
                    stage0_attempted = True
                    try:
                        initial_snap, initial_selection = _run_stage0_init(run_ctx, train_ids, base_seed)
                    except BudgetExhausted as exc:
                        reason = runtime.stop_reason() or str(exc)
                        return runtime.finish_selected(
                            reason, [root], root, selected_evaluation=baseline.get("evaluation_id")
                        )
                state = {
                    "current": initial_snap,
                    "path": skill_path,
                    "selection": initial_selection,
                    "stage0_attempted": stage0_attempted,
                    "ema": 0.0,
                    "memory": MomentumTracker().to_dict(),
                    "failures": 0,
                    "optimizer_history": [],
                }
                runtime.record("skilladam:init:state", state)

        if runtime.max_attempts == 0:
            return runtime.finish_selected(
                "attempt_limit", [root], root, selected_evaluation=baseline.get("evaluation_id")
            )

        stage0_ran = bool(state.get("stage0_attempted")) or (
            config["stage0_enabled"] and state.get("current") != root
        )
        stage0_used = 1 if stage0_ran else 0
        if runtime.max_attempts > 0:
            attempt_cap = max(0, runtime.max_attempts - stage0_used)
        else:
            attempt_cap = int(config["max_iterations"])
        max_steps = min(int(config["max_iterations"]), attempt_cap)
        batches = _build_batches(train_ids, config, seed=base_seed, max_steps=max_steps)

        reason = "stream_finished"
        limit = min(len(batches), max_steps)
        for step in runtime.rounds("skilladam", start, limit=limit):
            round_key = f"skilladam:round:{step}:state"
            saved = runtime.load_record(round_key)
            if saved is not None:
                state = dict(saved)
                continue
            if state.get("selection") and step >= int(config["min_iterations"]):
                if int(state.get("failures", 0)) >= int(config["max_failures"]):
                    reason = "early_stop_consecutive_failures"
                    break
            if runtime.stop_reason():
                decision_saved = runtime.load_record(f"skilladam:round:{step}:decision")
                if decision_saved is not None:
                    state = dict(decision_saved)
                reason = runtime.stop_reason()
                break
            try:
                state = _run_iteration_step(run_ctx, state, step, batches[step])
                runtime.commit_round("skilladam", step, state, [state["current"]])
                runtime.record(round_key, state)
            except BudgetExhausted as exc:
                reason = runtime.stop_reason() or str(exc)
                break

        selection = state.get("selection")
        if selection:
            attempt_id, eval_id = selection
            return runtime.finish_candidate_search(
                reason,
                retained_attempts=[attempt_id],
                selected_attempt=attempt_id,
                evaluation_id=eval_id,
            )
        return runtime.finish_selected(reason, [root], root, selected_evaluation=baseline.get("evaluation_id"))


Orchestrator = SkillAdamOrchestrator
