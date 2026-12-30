# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Dynamic Cheatsheet (DC-Cumulative offline adaptation) orchestrator.

Paper:
    Dynamic Cheatsheet: Test-Time Learning with Adaptive Memory
    (Mirac Suzgun et al., 2025, arXiv:2504.07952)

Reference repository:
    URL: https://github.com/suzgunmirac/dynamic-cheatsheet
    Version: commit ``5cfe3c37e8e52b1d858d0f3df46e7f17c50991b9``
    Core reference files:
        - ``dynamic_cheatsheet/language_model.py`` (``DynamicCheatsheet_Cumulative``)
        - ``dynamic_cheatsheet/utils/extractor.py``
        - ``prompts/curator_prompt_for_dc_cumulative.txt``
        - ``run_benchmark.py``
"""

from __future__ import annotations

import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from corsi.algorithm.dynamic_cheatsheet.config import normalize_config, prepare, validate_scope
from corsi.contracts.models import EditTask, FilterInput
from corsi.contracts.validation import InvalidEvaluationResult, InvalidOperatorOutput
from corsi.kernel.dispatch.worker import encode
from corsi.kernel.evaluation.evaluator import operator_feedback
from corsi.orchestration.context import runtime_seed
from corsi.orchestration.operator.shared.evidence import extract_train_item_evidence
from corsi.substrate.metering.llm_meter import BudgetExhausted

__all__ = ["DynamicCheatsheetOrchestrator", "Orchestrator", "normalize_config", "prepare", "validate_scope"]
configurable_operators = ("optimize", "filter")
fixed_operators = {}
RETIRES_ORCHESTRATOR_SEED = True


@dataclass(frozen=True)
class _StreamContext:
    runtime: Any
    config: dict[str, Any]
    target_path: str
    baseline: dict[str, Any]
    metric: str | None
    direction: str


def _resolve_target_path(runtime, root: str) -> str:
    view = runtime.view(root)
    editable = tuple(path for path in sorted(view.files) if runtime.file_access(path) == "editable")
    if len(editable) != 1:
        raise InvalidOperatorOutput("Dynamic Cheatsheet Scope must resolve to exactly one editable UTF-8 prompt file")
    path = editable[0]
    raw = view.files.get(path)
    if raw is None or b"\0" in raw:
        raise InvalidOperatorOutput(f"Dynamic Cheatsheet editable file must be valid UTF-8 text: {path}")
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InvalidOperatorOutput(f"Dynamic Cheatsheet editable file must be valid UTF-8: {path}") from exc
    return path


def _metric_direction(report: Mapping[str, Any], metric: str | None) -> str:
    if not metric:
        return "maximize"
    conditions = report.get("conditions")
    if isinstance(conditions, Mapping):
        metrics = conditions.get("metrics")
        if isinstance(metrics, Mapping):
            meta = metrics.get(metric)
            if isinstance(meta, Mapping) and meta.get("direction") in ("maximize", "minimize"):
                return str(meta.get("direction"))
    return "maximize"


def _metric_score(report: Mapping[str, Any], metric: str | None) -> float | None:
    if not metric:
        return None
    metrics = report.get("metrics")
    if not isinstance(metrics, Mapping):
        return None
    val = metrics.get(metric)
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    return float(val)


def _is_better(candidate: float, reference: float, direction: str) -> bool:
    return candidate > reference if direction == "maximize" else candidate < reference


def _build_stream(tasks: Sequence[Any], config: Mapping[str, Any], *, seed: int) -> list[tuple[int, int, Any]]:
    """Build deterministic ``[(epoch_idx, item_idx, task), ...]`` stream across epochs."""
    stream: list[tuple[int, int, Any]] = []
    for epoch in range(int(config["max_epochs"])):
        epoch_tasks = list(tasks)
        if config["shuffle"]:
            random.Random(seed + epoch * 1009).shuffle(epoch_tasks)
        for item_idx, task in enumerate(epoch_tasks):
            for _ in range(int(config["max_num_rounds"])):
                stream.append((epoch, item_idx, task))
    return stream


def _run_step(
    sctx: _StreamContext,
    step: int,
    parent: str,
    task: Any,
    *,
    epoch: int,
    previous_answers: list[str],
) -> tuple[str | None, str | None]:
    """Execute one DC-Cumulative rollout + curator step; return ``(next_snapshot, answer)``."""
    runtime = sctx.runtime
    config = sctx.config
    attempt = f"attempt-{step}"
    runtime.start(attempt, parent=parent, evolution_round=step)

    report = runtime.evaluate(
        f"{attempt}:train",
        parent,
        "train",
        attempt,
        (task.task_id,),
        accept_completed_on_stop=True,
    )
    if not report.get("complete"):
        runtime.finish_attempt(attempt, "failed", "Train rollout interrupted", parent=parent)
        return None, None

    item = operator_feedback(report)["items"][0]
    evidence = extract_train_item_evidence(item)
    trace = evidence["trace"]
    if isinstance(trace, str):
        trace = trace.strip()
    answer = str(evidence["answer"] or "").strip()
    if item.get("status") != "graded" or not (answer or trace):
        runtime.finish_attempt(attempt, "failed", "No usable Train output", parent=parent)
        return parent, None

    output = {key: evidence[key] for key in ("task_prompt", "answer", "trace", "error") if evidence[key]}
    curator_inputs = {
        "target_path": sctx.target_path,
        "question": task.public_input,
        "output": output,
        "step_label": f"epoch={epoch + 1}, step={step + 1}, task={task.task_id}",
        "previous_answers": list(previous_answers),
        "storage_mode": config["storage_mode"],
        "cheatsheet_header": config["cheatsheet_header"],
        "initial_cheatsheet": config["initial_cheatsheet"],
        "max_sheet_chars": config["max_sheet_chars"],
        "max_evidence_chars": config["max_evidence_chars"],
        "max_trace_chars": config["max_trace_chars"],
        "max_parse_retries": config["max_parse_retries"],
    }
    new_snap, receipt = runtime.edit(
        f"{attempt}:optimize",
        parent,
        runtime.operator_spec("optimize"),
        request=EditTask(focus_paths=(sctx.target_path,), stage_notes=curator_inputs),
        origin_parent_id=parent,
        slot="optimize",
    )
    candidate = new_snap.snapshot_id
    if candidate == parent and not receipt.tool_artifacts:
        status_info = runtime.artifact(f"{attempt}:optimize", "dc-curator-status", required=False) or {}
        if status_info.get("reason") == "unchanged":
            runtime.finish_attempt(
                attempt,
                "no_change",
                "Curator kept cheatsheet unchanged",
                parent=parent,
                require_parent_evaluation=False,
            )
        else:
            runtime.finish_attempt(attempt, "failed", "No valid cheatsheet change", parent=parent)
        return parent, answer

    diff_obj = runtime.state.diff(candidate, against=parent)
    mutation = dict(snapshot_id=candidate, diff=encode(diff_obj.files))
    runtime.record_candidate(attempt, parent, mutation, report)
    decision = runtime.compute(
        f"{attempt}:filter",
        runtime.operator_spec("filter"),
        request=FilterInput(
            parent=runtime.view(parent),
            candidate=runtime.view(candidate),
            diff=diff_obj,
            rollout=report,
        ),
        target_snapshot_id=candidate,
        slot="filter",
        role="filter",
    )
    if not decision.accepted:
        runtime.finish_attempt(attempt, "rejected_filter", decision.reason, parent=parent, candidate=candidate)
        return parent, answer

    runtime.retain_update(attempt, parent, candidate, "Dynamic Cheatsheet Train update")
    runtime.activate(candidate, key=f"{attempt}:activate")
    return candidate, answer


def _update_best_val(
    sctx: _StreamContext,
    state: dict[str, Any],
    snapshot_id: str,
    val_report: Mapping[str, Any],
) -> None:
    eval_id = str(val_report.get("evaluation_id") or "")
    if eval_id and eval_id not in state["eval_ids"]:
        state["eval_ids"].append(eval_id)
    score = _metric_score(val_report, sctx.metric)
    if score is None:
        return
    best_score = state.get("best_val_score")
    if best_score is None or _is_better(score, float(best_score), sctx.direction):
        state["best"] = snapshot_id
        state["best_val_eval_id"] = eval_id
        state["best_val_score"] = score


class DynamicCheatsheetOrchestrator:
    """Offline cumulative Dynamic Cheatsheet orchestrator with optional Validation selection."""

    @staticmethod
    def run(ctx):
        runtime, config, root = ctx.runtime, dict(ctx.config), ctx.root
        target_path = _resolve_target_path(runtime, root)
        train_tasks = [task for task in runtime.tasks if task.split == "train"]
        if not train_tasks:
            raise InvalidEvaluationResult("Dynamic Cheatsheet requires a nonempty Train split")

        baseline = runtime.evaluate("baseline", root, "val")
        if not baseline.get("complete"):
            return runtime.finish_selected(runtime.stop_reason() or "baseline_failed", [], None)

        metric = runtime.config.get("primary_metric")
        direction = _metric_direction(baseline, metric)
        sctx = _StreamContext(
            runtime=runtime,
            config=config,
            target_path=target_path,
            baseline=baseline,
            metric=metric,
            direction=direction,
        )

        base_seed = runtime_seed(runtime, config)
        stream = _build_stream(train_tasks, config, seed=base_seed)
        start, imported = runtime.import_round("dynamic_cheatsheet")
        if imported is not None:
            state = dict(imported)
            state.setdefault("best", root)
            state.setdefault("best_val_eval_id", "baseline")
            state.setdefault("best_val_score", _metric_score(baseline, metric))
            state.setdefault("eval_ids", ["baseline"])
            state.setdefault("last_task_key", None)
            state.setdefault("previous_answers", [])
            state.setdefault("last_val_snapshot", None)
            state.setdefault("last_val_eval_id", None)
        else:
            state = {
                "current": root,
                "best": root,
                "best_val_eval_id": "baseline",
                "best_val_score": _metric_score(baseline, metric),
                "eval_ids": ["baseline"],
                "last_task_key": None,
                "previous_answers": [],
                "last_val_snapshot": root,
                "last_val_eval_id": "baseline",
            }

        if runtime.max_attempts == 0:
            return runtime.finish_selected("attempt_limit", [root], root, selected_evaluation="baseline")

        limit = min(len(stream), runtime.max_attempts) if runtime.max_attempts > 0 else len(stream)
        val_every = config.get("val_every_n_steps")
        reason = "stream_finished"

        try:
            for step in runtime.rounds("dynamic_cheatsheet", start, limit=limit):
                round_key = f"dc:round:{step}:state"
                saved = runtime.load_record(round_key)
                if saved is not None:
                    state = dict(saved)
                    continue
                val_key = f"dc:round:{step}:val"
                if runtime.stop_reason():
                    val_saved = runtime.load_record(val_key)
                    if val_saved is not None:
                        state = dict(val_saved)
                    reason = runtime.stop_reason()
                    break
                epoch, _, task = stream[step]
                task_key = f"{epoch}:{task.task_id}"
                prev_answers = list(state["previous_answers"]) if state.get("last_task_key") == task_key else []
                updated, answer = _run_step(
                    sctx,
                    step,
                    str(state["current"]),
                    task,
                    epoch=epoch,
                    previous_answers=prev_answers,
                )
                if updated is None:
                    reason = runtime.stop_reason() or "incomplete_train"
                    break
                state["current"] = updated
                state["last_task_key"] = task_key
                if answer:
                    prev_answers.append(f"Round {len(prev_answers) + 1}: {answer}")
                state["previous_answers"] = prev_answers

                periodic_val = bool(val_every) and (step + 1) % int(val_every) == 0
                if periodic_val and updated != root and not runtime.stop_reason():
                    val_eval_id = f"dc:val:step-{step + 1}"
                    val_report = runtime.evaluate(val_eval_id, updated, "val")
                    if val_report.get("complete"):
                        _update_best_val(sctx, state, updated, val_report)
                        state["last_val_snapshot"] = updated
                        state["last_val_eval_id"] = str(val_report["evaluation_id"])
                        runtime.record(val_key, state)

                retained_round = list(dict.fromkeys([state["current"], state["best"]]))
                runtime.commit_round("dynamic_cheatsheet", step, state, retained_round)
                runtime.record(round_key, state)

            if reason == "stream_finished":
                current = str(state["current"])
                if current == root:
                    validation = baseline
                elif state.get("last_val_snapshot") == current and state.get("last_val_eval_id"):
                    validation = {"complete": True, "evaluation_id": str(state["last_val_eval_id"])}
                else:
                    validation = runtime.evaluate("dc:frozen-validation", current, "val")
                    if validation.get("complete"):
                        _update_best_val(sctx, state, current, validation)
                        state["last_val_snapshot"] = current
                        state["last_val_eval_id"] = str(validation["evaluation_id"])
                if validation.get("complete"):
                    if config["select_best_val"]:
                        chosen = str(state["best"])
                        chosen_eval = str(state["best_val_eval_id"])
                    else:
                        chosen = current
                        chosen_eval = str(validation["evaluation_id"])
                    retained = list(dict.fromkeys([chosen, current]))
                    return runtime.finish_selected(reason, retained, chosen, selected_evaluation=chosen_eval)
                reason = runtime.stop_reason() or "incomplete_validation"
        except BudgetExhausted:
            reason = runtime.stop_reason() or "budget_exhausted"

        if config["select_best_val"]:
            chosen = str(state["best"])
            chosen_eval = str(state["best_val_eval_id"])
            retained = list(dict.fromkeys([chosen, str(state["current"])]))
            return runtime.finish_selected(reason, retained, chosen, selected_evaluation=chosen_eval)
        current = str(state["current"])
        return runtime.finish_selected(reason, [current], current)


Orchestrator = DynamicCheatsheetOrchestrator
