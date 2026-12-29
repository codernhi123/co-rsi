# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Rollout sampling and candidate retention helpers."""

from __future__ import annotations

import hashlib
import inspect
import json
import time
from collections.abc import Mapping, Sequence
from typing import Any

from corsi.contracts.evaluation import RolloutBatch
from corsi.contracts.interfaces import StatePermissionError
from corsi.contracts.models import CandidateRecord, RolloutPlan, TaskPoolRef
from corsi.orchestration.engine.call_records import _check_not_cancelled, _try_load_reusable_train_report
from corsi.substrate.storage.decontaminate import DecontaminationGuard


def _check_train_task_ids(kernel: Any, task_ids: Sequence[str] | None) -> tuple[str, ...] | None:
    if not task_ids:
        return None
    non_train = {
        task.task_id
        for task in getattr(kernel, "tasks", ())
        if getattr(task, "split", "train") in ("val", "test")
    }
    forbidden = [tid for tid in task_ids if tid in non_train]
    if forbidden:
        raise StatePermissionError(f"rt.rollout forbids val/test task_ids: {forbidden}")
    return tuple(task_ids)


def _check_task_pool_decontamination(kernel: Any, task_pool: TaskPoolRef | None) -> None:
    if task_pool is None:
        return
    sealed_tasks = [
        task for task in getattr(kernel, "tasks", ()) if getattr(task, "split", "") in ("val", "test")
    ]
    guard = DecontaminationGuard.from_tasks(sealed_tasks)
    for row in task_pool.tasks:
        if guard.is_contaminated(dict(row)):
            raise StatePermissionError(
                f"Task pool {task_pool.pool_id!r} failed decontamination check against val/test"
            )


def _evaluate_supports_kwargs(evaluate_fn: Any) -> bool:
    try:
        params = inspect.signature(evaluate_fn).parameters.values()
        return any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params)
    except (TypeError, ValueError):
        return False


def run_rollout(
    kernel: Any,
    key: str,
    snapshot_id: str | Sequence[str],
    *,
    plan: RolloutPlan | None = None,
    task_ids: Sequence[str] | None = None,
    task_pool: TaskPoolRef | None = None,
    repetitions: int | None = None,
    seed: int | None = None,
    temperature: float | None = None,
    grade: bool = True,
    capture_rl_tokens: bool = False,
    label: str | None = None,
    attempt: str | None = None,
) -> RolloutBatch:
    eff_task_ids = _check_train_task_ids(
        kernel,
        task_ids if task_ids is not None else (plan.task_ids if plan is not None else None),
    )
    eff_pool = task_pool if task_pool is not None else (plan.task_pool if plan is not None else None)
    _check_task_pool_decontamination(kernel, eff_pool)
    snap_ids = (snapshot_id,) if isinstance(snapshot_id, str) else tuple(snapshot_id)
    if not snap_ids:
        raise ValueError("rt.rollout requires at least one snapshot_id")
    started = time.perf_counter()
    eff_reps = (
        repetitions
        if repetitions is not None
        else (plan.repetitions if plan is not None and plan.repetitions != 1 else None)
    )
    eff_seed = plan.seed if plan is not None and seed is None else seed
    eff_temp = plan.temperature if plan is not None and temperature is None else temperature
    eff_grade = plan.grade if plan is not None and grade is True else grade
    eff_capture = plan.capture_rl_tokens if plan is not None and not capture_rl_tokens else capture_rl_tokens
    reuse_id = getattr(plan, "reuse_result_id", None) if plan is not None else None
    accepts_kwargs = _evaluate_supports_kwargs(kernel.evaluate)
    eval_extra: dict[str, Any] = {}
    if accepts_kwargs:
        eval_extra = {
            "seed": eff_seed,
            "temperature": eff_temp,
            "grade": eff_grade,
            "capture_rl_tokens": eff_capture,
        }
        if eff_reps is not None:
            eval_extra["repetitions"] = eff_reps
        if eff_pool is not None and eff_pool.tasks:
            from corsi.contracts.benchmark import Task

            converted = []
            for idx_task, row in enumerate(eff_pool.tasks):
                if hasattr(row, "task_id"):
                    converted.append(row)
                elif isinstance(row, Mapping):
                    tid = str(row.get("task_id", f"{eff_pool.pool_id}:{idx_task}"))
                    pub = dict(row.get("public_input")) if isinstance(row.get("public_input"), Mapping) else dict(row)
                    cid = str(
                        row.get("content_id")
                        or hashlib.sha256(json.dumps(pub, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]
                    )
                    converted.append(Task(task_id=tid, content_id=cid, split="train", public_input=pub))
            if converted:
                eval_extra["tasks_override"] = tuple(converted)
    items: list[dict] = []
    combined_scores: dict[str, float] = {}
    metrics_acc: dict[str, list[float]] = {}
    metrics: dict[str, float] = {}
    last_report: dict | None = None
    last_eval_id: str | None = None
    primary_metric = kernel.config.get("primary_metric") or "score"
    is_multi = len(snap_ids) > 1
    for idx, snap_id in enumerate(snap_ids):
        eval_id = key if not is_multi else f"{key}:{idx}"
        report = None
        archive = getattr(kernel, "archive", None)
        from corsi.substrate.storage.run_events import event_context

        ctx_token = None
        if attempt is not None:
            local_ctx = dict(event_context.get())
            local_ctx.setdefault("call_id", f"{attempt}:rollout")
            local_ctx.setdefault("attempt_id", attempt)
            local_ctx.setdefault("stage", "rollout")
            ctx_token = event_context.set(local_ctx)
        try:
            if reuse_id:
                report = _try_load_reusable_train_report(archive, reuse_id, snap_id)
                can_record_ref = report is not None and attempt is not None and archive is not None
                if can_record_ref and getattr(kernel, "journal", None) is not None:
                    kernel.journal.put(
                        f"{attempt}:rollout-reference",
                        dict(run_id=archive.run_id, evaluation_id=reuse_id),
                    )
            if report is None:
                report = _try_load_reusable_train_report(archive, eval_id, snap_id)
            if report is None:
                _check_not_cancelled(kernel)
                call_extra = dict(eval_extra)
                if accepts_kwargs:
                    call_extra["raise_on_stop"] = True
                    call_extra["accept_completed_on_stop"] = True
                report = kernel.evaluate(
                    eval_id,
                    snap_id,
                    "train",
                    attempt,
                    list(eff_task_ids) if eff_task_ids is not None else None,
                    **call_extra,
                )
                if not report.get("complete", True):
                    _check_not_cancelled(kernel)
        finally:
            if ctx_token is not None:
                event_context.reset(ctx_token)
        last_report = report
        last_eval_id = str(report.get("evaluation_id", eval_id))
        cond = report.get("conditions") or {}
        if cond.get("primary_metric"):
            primary_metric = str(cond["primary_metric"])
        snap_metrics = {str(k): float(v) for k, v in (report.get("metrics") or {}).items()}
        if is_multi:
            for mk, mv in snap_metrics.items():
                metrics_acc.setdefault(mk, []).append(mv)
        else:
            metrics = snap_metrics
        snap_task_scores: dict[str, float] = {}
        for item in report.get("items") or ():
            row_copy = dict(item)
            if is_multi:
                row_copy.setdefault("snapshot_id", snap_id)
            items.append(row_copy)
            tid = item.get("task_id")
            scores = item.get("scores") or {}
            if tid and scores:
                val = scores.get(primary_metric) if primary_metric in scores else next(iter(scores.values()))
                if val is not None:
                    snap_task_scores[str(tid)] = float(val)
                    score_key = f"{snap_id}:{tid}" if is_multi else str(tid)
                    combined_scores[score_key] = float(val)
        failed = not bool(report.get("complete", True))
        try:
            kernel.run_state.record(snap_id)
        except KeyError:
            kernel.run_state.register_root(snap_id)
        kernel.run_state.attach_rollout_scores(
            eval_id,
            snap_id,
            train_metrics=snap_metrics,
            train_task_scores=snap_task_scores,
            failed=failed,
        )
    if is_multi:
        metrics = {mk: sum(vals) / len(vals) for mk, vals in metrics_acc.items() if vals}
    rl_ref = (last_report or {}).get("rl_dataset_ref") if isinstance(last_report, Mapping) else None
    batch = RolloutBatch(
        key=key,
        snapshot_ids=snap_ids,
        evaluation_id=last_eval_id,
        items=tuple(items),
        metrics=metrics,
        per_task_scores=combined_scores,
        primary_metric=primary_metric,
        rl_dataset_ref=rl_ref,
        report=last_report,  # type: ignore[arg-type]
    )
    duration_ms = (time.perf_counter() - started) * 1000.0
    timeout_s = kernel.hooks.resolve_timeout("rollout", "rollout")
    kernel.hooks.emit_event(
        kernel.events,
        op_kind="rollout",
        slot="rollout",
        key=key,
        status="ok",
        duration_ms=duration_ms,
        extra={
            **kernel.hooks.attribution("rollout", "rollout"),
            "timeout_s": timeout_s,
            "repetitions": eff_reps if eff_reps is not None else 1,
            "seed": eff_seed,
            "temperature": eff_temp,
            "grade": eff_grade,
            "capture_rl_tokens": eff_capture,
            **({"label": label} if label else {}),
        },
    )
    return batch


def run_retain(
    kernel: Any,
    key: str,
    snapshot_id: str,
    *,
    parents: Sequence[str],
    kind: str = "promoted",
    evidence_ids: Sequence[str] = (),
    reason: str = "",
) -> CandidateRecord:
    record = kernel.run_state.retain(
        key,
        snapshot_id,
        parents=tuple(parents),
        kind=kind,
        evidence_ids=tuple(evidence_ids),
        reason=reason,
    )
    journal = getattr(kernel, "journal", None)
    archive = getattr(kernel, "archive", None)
    if journal is not None and archive is not None and callable(getattr(kernel, "snapshot_reference", None)):
        snap_ref = kernel.snapshot_reference(snapshot_id)
        if not archive.query(kind="snapshot_recorded", snapshot=snap_ref):
            if archive.get(f"{key}:start") is None:
                start_kwargs: dict[str, Any] = {"attempt_id": key, "metadata": {"retain": True}}
                if parents:
                    start_kwargs["parent"] = kernel.snapshot_reference(parents[0])
                journal.event(f"{key}:start", "attempt_started", **start_kwargs)
            journal.event(
                f"retain-snapshot:{key}",
                "snapshot_recorded",
                attempt_id=key,
                snapshot=snap_ref,
            )
    if kind == "promoted":
        from corsi.kernel.state.versions import promote

        promote(kernel, snapshot_id, key)
    timeout_s = kernel.hooks.resolve_timeout("retain", "retain")
    kernel.hooks.emit_event(
        kernel.events,
        op_kind="retain",
        slot="retain",
        key=key,
        status="ok",
        duration_ms=0.0,
        extra={
            **kernel.hooks.attribution("retain", "retain"),
            "timeout_s": timeout_s,
            "snapshot_id": snapshot_id,
            "kind": kind,
        },
    )
    return record
