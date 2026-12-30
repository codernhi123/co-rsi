# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""TextGrad batch prompt/variable optimization orchestrator with Validation Revert.

Paper:
    TextGrad: Automatic "Differentiation" via Text
    (Yuksekgonul et al., Nature 2025, arXiv:2406.07496)

Reference repository:
    URL: https://github.com/zou-group/textgrad
    Version: commit ``75e912e210864b61999781778cdf756d4468120f`` (2025-07-25)
    Core reference files:
        - ``evaluation/prompt_optimization.py``
        - ``textgrad/optimizer/optimizer.py``
"""

from __future__ import annotations

import json
import random

from corsi.algorithm.textgrad.config import normalize_config, prepare
from corsi.contracts.models import DiagnoseInput, EditTask, FilterInput, GateInput
from corsi.kernel.batching import FAILURES
from corsi.kernel.dispatch.worker import encode
from corsi.orchestration.context import runtime_max_attempts, runtime_seed
from corsi.substrate.metering.llm_meter import BudgetExhausted

__all__ = ["Orchestrator", "TextGradOrchestrator", "normalize_config", "prepare"]
configurable_operators = ("diagnose", "optimize", "filter", "gate")
required_training_splits = frozenset({"train"})
RETIRES_ORCHESTRATOR_SEED = True


def _metric_value(runtime, report: dict) -> tuple[float, str]:
    metric = runtime.config.get("primary_metric")
    metrics = report.get("metrics") or {}
    val = float(metrics.get(metric))
    conditions = report.get("conditions") or {}
    metric_meta = (conditions.get("metrics") or {}).get(metric) or {}
    direction = str(metric_meta.get("direction") or "maximize")
    return val, direction


def _not_worse(runtime, candidate_report: dict, incumbent_report: dict) -> bool:
    """TextGrad Validation Revert rule: revert only when strictly worse (ties are kept)."""
    cand, direction = _metric_value(runtime, candidate_report)
    inc, _ = _metric_value(runtime, incumbent_report)
    return cand >= inc if direction == "maximize" else cand <= inc


def _editable_text_paths(runtime, snapshot_id: str) -> tuple[list[str], dict[str, str]]:
    snap = runtime.snapshot(snapshot_id)
    files = snap.files if hasattr(snap, "files") else {}
    paths: list[str] = []
    texts: dict[str, str] = {}
    for path, entry in sorted(files.items()):
        if runtime.file_access(path) != "editable":
            continue
        raw = entry.content if hasattr(entry, "content") else entry
        if not isinstance(raw, (bytes, bytearray)) or b"\0" in raw:
            continue
        try:
            decoded = bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            continue
        paths.append(path)
        texts[path] = decoded
    return paths, texts


def _append_bounded(history_map: dict[str, list[str]], updates: dict[str, str], limit: int) -> dict[str, list[str]]:
    if limit <= 0:
        return {}
    merged = {path: list(items) for path, items in history_map.items()}
    for path, value in updates.items():
        if not value:
            continue
        items = list(merged.get(path) or ())
        items.append(value)
        merged[path] = items[-limit:]
    return merged


def _extract_raw_gradients(diagnosis) -> dict[str, str]:
    summary = getattr(diagnosis, "summary", None)
    if not isinstance(summary, str) or not summary.strip():
        return {}
    try:
        plan = json.loads(summary)
    except json.JSONDecodeError:
        return {}
    variables = plan.get("variables")
    if not isinstance(variables, dict):
        return {}
    extracted: dict[str, str] = {}
    for path, entry in variables.items():
        if isinstance(entry, dict):
            raw_grad = entry.get("raw_gradient_text")
            if isinstance(raw_grad, str) and raw_grad.strip():
                extracted[path] = raw_grad.strip()
    return extracted


def _record_eval_id(eval_ids: list[str], evaluation_id: str | None) -> list[str]:
    updated = list(eval_ids)
    if isinstance(evaluation_id, str) and evaluation_id and evaluation_id not in updated:
        updated.append(evaluation_id)
    return updated


def _apply_step_validation(
    runtime,
    *,
    attempt: str,
    step: int,
    parent: str,
    candidate: str,
    state: dict,
    every_step_val: bool,
) -> dict:
    val_report = runtime.evaluate(f"{attempt}:val", candidate, "val", attempt)
    eval_ids = _record_eval_id(state.get("eval_ids") or [], val_report.get("evaluation_id"))
    if not val_report.get("complete"):
        runtime.finish_attempt(
            attempt,
            "failed",
            "Incomplete validation report",
            parent=parent,
            candidate=candidate,
            require_parent_evaluation=False,
        )
        return dict(state, eval_ids=eval_ids)

    if every_step_val:
        inc_report = runtime.evaluation_report(state.get("current_validation"))
        decision = runtime.compute(
            f"{attempt}:gate",
            runtime.operator_spec("gate"),
            request=GateInput(candidate_val=val_report, parent_val=inc_report),
            target_snapshot_id=candidate,
            slot="gate",
            role="gate",
        )
        accepted = bool(decision.accepted)
        runtime.conclude_gate(
            attempt,
            parent,
            candidate,
            decision,
            (inc_report, val_report),
            accept=accepted,
        )
        if not accepted:
            return dict(state, eval_ids=eval_ids)
        val_id = val_report.get("evaluation_id")
        best = state.get("best")
        best_val = state.get("best_validation")
        best_report = runtime.evaluation_report(best_val)
        if _not_worse(runtime, val_report, best_report):
            best = candidate
            best_val = val_id
        return dict(
            state,
            current=candidate,
            current_validation=val_id,
            validated=candidate,
            best=best,
            best_validation=best_val,
            eval_ids=eval_ids,
        )

    runtime.retain_update(attempt, parent, candidate, "TextGrad periodic validation update")
    best_report = runtime.evaluation_report(state.get("best_validation"))
    val_id = val_report.get("evaluation_id")
    if _not_worse(runtime, val_report, best_report):
        runtime.activate(candidate, key=f"{attempt}:activate")
        return dict(
            state,
            current=candidate,
            current_validation=val_id,
            validated=candidate,
            best=candidate,
            best_validation=val_id,
            eval_ids=eval_ids,
        )
    best_snap = state.get("best")
    runtime.activate(best_snap, key=f"{attempt}:revert")
    return dict(
        state,
        current=best_snap,
        current_validation=state.get("best_validation"),
        validated=best_snap,
        eval_ids=eval_ids,
    )


def _run_step(runtime, config: dict, step: int, state: dict, batch_ids: tuple[str, ...]) -> dict:
    key = f"textgrad:step:{step}"
    saved = runtime.load_record(key)
    if saved is not None:
        return dict(saved)

    attempt = f"attempt-{step}"
    current = str(state.get("current"))
    runtime.start(attempt, parent=current)
    train_inputs = {task.task_id: task.public_input for task in runtime.tasks if task.split == "train"}

    try:
        rollout = runtime.evaluate(f"{attempt}:train", current, "train", attempt, batch_ids)
    except FAILURES as exc:
        runtime.fail(attempt, str(exc))
        runtime.record(key, state)
        return state

    eval_ids = _record_eval_id(state.get("eval_ids") or [], rollout.get("evaluation_id"))
    next_state = dict(state, eval_ids=eval_ids)
    target_paths, current_texts = _editable_text_paths(runtime, current)
    if not target_paths:
        runtime.finish_attempt(
            attempt,
            "no_change",
            "No editable UTF-8 text variables in Scope",
            parent=current,
            require_parent_evaluation=(next_state.get("validated") == current),
        )
        runtime.record(key, next_state)
        return next_state

    payload = dict(
        config,
        target_paths=target_paths,
        step=step,
        momentum_history=state.get("momentum_history") or {},
        gradient_memory_history=state.get("gradient_memory") or {},
    )
    stage_notes = {"textgrad": payload, "step": step}

    try:
        diagnosis = runtime.compute(
            f"{attempt}:diagnose",
            runtime.operator_spec("diagnose"),
            request=DiagnoseInput(
                parent=runtime.view(current),
                rollout=rollout,
                focus_paths=tuple(target_paths),
                train_inputs=train_inputs,
                stage_notes=stage_notes,
            ),
            slot="diagnose",
            role="diagnose",
        )
        runtime.checkpoint("textgrad:diagnosed")
        new_snap, receipt = runtime.edit(
            f"{attempt}:optimize",
            current,
            runtime.operator_spec("optimize"),
            request=EditTask(
                focus_paths=tuple(target_paths),
                instruction=diagnosis.summary,
                stage_notes=stage_notes,
            ),
            origin_parent_id=current,
            slot="optimize",
        )
        candidate = new_snap.snapshot_id
        if candidate == current and not receipt.tool_artifacts:
            runtime.finish_attempt(
                attempt,
                "no_change",
                "No TextGrad variable change produced",
                parent=current,
                require_parent_evaluation=(next_state.get("validated") == current),
            )
            runtime.record(key, next_state)
            return next_state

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
            runtime.finish_attempt(
                attempt,
                "rejected_filter",
                check.reason,
                parent=current,
                candidate=candidate,
                require_parent_evaluation=False,
            )
            runtime.record(key, next_state)
            return next_state

        run_val = bool(config.get("run_validation", True))
        val_every = int(config.get("val_every_n_steps", 1))
        should_validate = run_val and ((step + 1) % val_every == 0)
        if should_validate:
            next_state = _apply_step_validation(
                runtime,
                attempt=attempt,
                step=step,
                parent=current,
                candidate=candidate,
                state=next_state,
                every_step_val=(val_every == 1 and next_state.get("validated") == current),
            )
        else:
            runtime.retain_update(attempt, current, candidate, "TextGrad batch gradient step")
            runtime.activate(candidate, key=f"{attempt}:activate")
            next_state = dict(next_state, current=candidate)

        momentum_limit = int(config.get("momentum_window", 0))
        grad_limit = int(config.get("gradient_memory", 0))
        if momentum_limit > 0:
            next_state["momentum_history"] = _append_bounded(
                next_state.get("momentum_history") or {},
                current_texts,
                momentum_limit,
            )
        if grad_limit > 0:
            next_state["gradient_memory"] = _append_bounded(
                next_state.get("gradient_memory") or {},
                _extract_raw_gradients(diagnosis),
                grad_limit,
            )

        runtime.record(key, next_state)
        return next_state
    except FAILURES as exc:
        runtime.fail(attempt, str(exc))
        runtime.record(key, next_state)
        return next_state


class TextGradOrchestrator:
    """Mini-batch textual backpropagation with TGD updates and Validation Revert."""

    @staticmethod
    def run(ctx):
        runtime, config, root = ctx.runtime, dict(ctx.config), ctx.root
        train_ids = [task.task_id for task in runtime.tasks if task.split == "train"]
        if not train_ids:
            raise ValueError("TextGrad requires nonempty Train tasks")
        run_val = bool(config.get("run_validation", True))
        if run_val and not any(task.split == "val" for task in runtime.tasks):
            raise ValueError("TextGrad with run_validation=true requires nonempty Validation tasks")

        best_validation = None
        validated = None
        initial_evals: list[str] = []
        if run_val:
            baseline = runtime.evaluate("baseline", root, "val")
            if not baseline.get("complete"):
                return runtime.finish_selected(runtime.stop_reason() or "baseline_failed", [], None)
            best_validation = baseline.get("evaluation_id")
            validated = root
            initial_evals = _record_eval_id(initial_evals, best_validation)

        start, imported = runtime.import_round("textgrad")
        if imported:
            state = dict(imported)
        else:
            state = {
                "current": root,
                "current_validation": best_validation,
                "best": root,
                "best_validation": best_validation,
                "validated": validated,
                "eval_ids": initial_evals,
                "momentum_history": {},
                "gradient_memory": {},
            }

        batch_size = int(config.get("batch_size", 3))
        batches_per_epoch = (len(train_ids) + batch_size - 1) // batch_size
        steps_limit = config.get("steps_per_epoch")
        steps_per_epoch = min(batches_per_epoch, int(steps_limit)) if steps_limit is not None else batches_per_epoch
        total_steps = int(config.get("max_epochs", 3)) * steps_per_epoch
        cap = runtime_max_attempts(runtime)
        if cap is not None:
            total_steps = min(total_steps, cap)

        reason = "max_epochs"
        for step in runtime.rounds("textgrad", start, limit=total_steps):
            stop = runtime.stop_reason()
            if stop and not runtime.started(f"attempt-{step}"):
                reason = stop
                break

            epoch, offset = divmod(step, steps_per_epoch)
            ordered = list(train_ids)
            if config.get("shuffle", True):
                random.Random(runtime_seed(runtime, config) + epoch * 1000).shuffle(ordered)
            batch_start = offset * batch_size
            batch_end = (offset + 1) * batch_size
            batch_ids = tuple(ordered[batch_start:batch_end])

            try:
                state = _run_step(runtime, config, step, state, batch_ids)
                tracked = [s for s in (state.get("current"), state.get("best")) if isinstance(s, str) and s]
                runtime.commit_round("textgrad", step, state, tracked)
            except BudgetExhausted as exc:
                reason = str(exc)
                break

        need_final_val = run_val and state.get("validated") != state.get("current") and runtime.stop_reason() is None
        if need_final_val:
            try:
                final_val = runtime.evaluate("textgrad:final-validation", state.get("current"), "val")
                state["eval_ids"] = _record_eval_id(state.get("eval_ids") or [], final_val.get("evaluation_id"))
                state["validated"] = state.get("current")
                if final_val.get("complete"):
                    best_report = runtime.evaluation_report(state.get("best_validation"))
                    if _not_worse(runtime, final_val, best_report):
                        state["best"] = state.get("current")
                        state["best_validation"] = final_val.get("evaluation_id")
            except BudgetExhausted as exc:
                reason = str(exc)

        if reason == "max_epochs" and runtime.stop_reason() == "deadline":
            reason = "deadline"

        selected = state.get("best") if run_val else state.get("current")
        selected_eval = state.get("best_validation") if run_val else None
        runtime.promote(selected, key="textgrad:promotion")
        return runtime.finish_selected(
            reason,
            [selected],
            selected,
            selected_evaluation=selected_eval,
            textgrad_validation=run_val,
        )


Orchestrator = TextGradOrchestrator
