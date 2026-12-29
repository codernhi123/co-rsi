# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Wave concurrency map_ops and final validation selection helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from corsi.contracts.models import OpSpec, to_plain_data
from corsi.orchestration.capabilities import _resolve_direction, parallel_batch_context
from corsi.orchestration.engine.call_records import _extract_metric_value
from corsi.orchestration.engine.compute import run_compute_steps
from corsi.orchestration.engine.edit import run_edit_steps
from corsi.substrate.metering.llm_meter import BudgetExhausted


def _is_edit_op_spec(spec: OpSpec) -> bool:
    if spec.base_snapshot_id is None:
        return False
    if isinstance(spec.operator, Mapping):
        return True
    return callable(getattr(spec.operator, "edit", None))


def _item_runs_subprocess(item: Any, *, is_edit: bool) -> bool:
    if isinstance(item, Mapping):
        try:
            from corsi.kernel.runtime import operator_class

            cls = operator_class(item)
            return getattr(cls, "execution_mode", "subprocess") != "in_process"
        except (ImportError, AttributeError, KeyError, ValueError, TypeError):
            return True
    default_mode = "subprocess" if is_edit else "in_process"
    return getattr(item, "execution_mode", default_mode) == "subprocess"


def _spec_runs_subprocess(spec: OpSpec) -> bool:
    is_edit = _is_edit_op_spec(spec)
    op = spec.operator
    if isinstance(op, Sequence) and not isinstance(op, (str, bytes)):
        return any(_item_runs_subprocess(item, is_edit=is_edit) for item in op)
    return _item_runs_subprocess(op, is_edit=is_edit)


def run_map_ops(
    runtime: Any,
    key: str,
    specs: Sequence[OpSpec],
    *,
    max_concurrency: int | None = None,
) -> list[Any]:
    from corsi.orchestration.engine.dispatch import _BUSINESS_FAILURES, CallResult, _call_context

    if not specs:
        return []
    kernel = getattr(runtime, "_kernel", None)
    journal = getattr(kernel, "journal", None) if kernel is not None else None
    plan_keys = [spec.key for spec in specs]
    if key and journal is not None and callable(getattr(journal, "get", None)):
        plan_key = f"batch:{key}:plan"
        saved_plan = journal.get(plan_key)
        if isinstance(saved_plan, Mapping):
            if saved_plan.get("keys") != plan_keys:
                raise ValueError(f"Batch identity conflict for {key!r}")
        elif callable(getattr(journal, "put", None)):
            journal.put(plan_key, {"keys": plan_keys})

    def _finish_batch(results: list[Any]) -> list[Any]:
        if key and journal is not None and callable(getattr(journal, "put", None)):
            result_key = f"batch:{key}:result"
            if journal.get(result_key) is None:
                journal.put(
                    result_key,
                    {
                        "keys": plan_keys,
                        "statuses": ["failed" if r.failed else "completed" for r in results],
                    },
                )
        return results

    def _execute_one(spec: OpSpec) -> Any:
        try:
            if _is_edit_op_spec(spec):
                value = runtime.edit(
                    spec.key,
                    spec.base_snapshot_id,
                    spec.operator,
                    request=spec.request,
                    origin_parent_id=spec.origin_parent_id,
                    slot=spec.slot or "optimize",
                    label=spec.label,
                    config_override=spec.config_override,
                )
            else:
                value = runtime.compute(
                    spec.key,
                    spec.operator,
                    request=spec.request,
                    target_snapshot_id=spec.target_snapshot_id,
                    slot=spec.slot,
                    role=spec.role,
                    label=spec.label,
                    config_override=spec.config_override,
                )
            return CallResult(key=spec.key, value=value)
        except _BUSINESS_FAILURES as exc:
            return CallResult(key=spec.key, error=exc)

    def _execute_one_parallel(spec: OpSpec) -> Any:
        with parallel_batch_context():
            return _execute_one(spec)

    if len(specs) > 1:
        coordinator = getattr(kernel, "coordinator", None)
        can_coord = (
            kernel is not None
            and coordinator is not None
            and callable(getattr(coordinator, "run_calls", None))
        )
        if can_coord and any(_spec_runs_subprocess(spec) for spec in specs):
            eff_limit = (
                int(max_concurrency)
                if max_concurrency is not None
                else getattr(coordinator, "search_limit", len(specs))
            )
            if eff_limit is None or eff_limit > 1:
                def _make_factory(spec: OpSpec):
                    def _steps():
                        try:
                            steps_fn = getattr(runtime, "_op_spec_steps", None)
                            if callable(steps_fn):
                                value = yield from steps_fn(spec)
                            elif _is_edit_op_spec(spec):
                                value = yield from run_edit_steps(
                                    kernel,
                                    spec.key,
                                    spec.base_snapshot_id,
                                    spec.operator,
                                    request=spec.request,
                                    origin_parent_id=spec.origin_parent_id,
                                    slot=spec.slot or "optimize",
                                    label=spec.label,
                                    config_override=spec.config_override,
                                )
                            else:
                                value = yield from run_compute_steps(
                                    kernel,
                                    spec.key,
                                    spec.operator,
                                    request=spec.request,
                                    target_snapshot_id=spec.target_snapshot_id,
                                    slot=spec.slot,
                                    role=spec.role,
                                    label=spec.label,
                                    config_override=spec.config_override,
                                )
                            return CallResult(key=spec.key, value=value)
                        except _BUSINESS_FAILURES as exc:
                            return CallResult(key=spec.key, error=exc)

                    return _steps

                factories = [_make_factory(spec) for spec in specs]
                qualify_key = getattr(runtime, "_qualify_op_key", lambda k: k)
                contexts = [_call_context(kernel, qualify_key(spec.key)) for spec in specs]
                return _finish_batch(list(coordinator.run_calls(factories, limit=eff_limit, contexts=contexts)))
        if max_concurrency is not None and max_concurrency > 1:
            with ThreadPoolExecutor(max_workers=int(max_concurrency)) as pool:
                return _finish_batch(list(pool.map(_execute_one_parallel, specs)))
    return _finish_batch([_execute_one(spec) for spec in specs])


def run_select_final_on_val(
    kernel: Any,
    runtime: Any,
    key: str,
    *,
    root: str,
    candidates: Sequence[str],
    top_k: int | None = None,
    direction: str | None = None,
) -> dict[str, Any]:
    capped_candidates = list(candidates[:top_k]) if (top_k is not None and top_k > 0) else list(candidates)
    pool = list(dict.fromkeys((*capped_candidates, root)))
    primary_metric = kernel.config.get("primary_metric")
    resolved_direction = direction if direction in ("maximize", "minimize") else _resolve_direction(kernel)
    sign = 1.0 if resolved_direction == "maximize" else -1.0
    scores: list[tuple[str, float, str, dict[str, Any] | None]] = []
    unevaluated: list[tuple[int, str]] = []
    for idx, snap_id in enumerate(pool):
        val = runtime.state.val_score(snap_id)
        if val is None:
            unevaluated.append((idx, snap_id))
            continue
        metric_val = _extract_metric_value(val.metrics, primary_metric)
        if metric_val is not None:
            scores.append((snap_id, metric_val, val.evaluation_id, None))
    for idx, snap_id in unevaluated:
        try:
            report = runtime.evaluate(f"{key}:{idx}", snap_id, "val")
        except BudgetExhausted:
            break
        val = runtime.state.val_score(snap_id)
        if val is None:
            if (
                not isinstance(report, Mapping)
                or report.get("complete") is not True
                or not isinstance(report.get("metrics"), Mapping)
            ):
                continue
            metric_val = _extract_metric_value(report.get("metrics"), primary_metric)
            if metric_val is None:
                continue
            scores.append((snap_id, metric_val, str(report.get("evaluation_id", "")), dict(report)))
            continue
        metric_val = _extract_metric_value(val.metrics, primary_metric)
        if metric_val is None:
            continue
        scores.append((snap_id, metric_val, val.evaluation_id, report))
    if not scores:
        return {
            "selected_snapshot_id": root,
            "score": 0.0,
            "evaluation_id": "",
            "selected_evaluation": None,
            "candidates": [to_plain_data(s) if hasattr(s, "__dataclass_fields__") else s for s in pool],
        }
    best_id, best_score, best_eval_id, best_report = max(scores, key=lambda item: sign * item[1])
    if best_report is None and best_eval_id and getattr(kernel, "archive", None) is not None:
        try:
            from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder

            loaded = EvaluationRecorder(kernel.archive).load(best_eval_id)
            if loaded:
                best_report = loaded[-1].get("report")
        except (OSError, ValueError, KeyError, AttributeError):
            best_report = None
    return {
        "selected_snapshot_id": best_id,
        "score": best_score,
        "evaluation_id": best_eval_id,
        "selected_evaluation": best_report,
        "candidates": [to_plain_data(s) if hasattr(s, "__dataclass_fields__") else s for s in pool],
    }
