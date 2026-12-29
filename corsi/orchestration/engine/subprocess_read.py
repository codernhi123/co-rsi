# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Subprocess execution helpers for ReadOperator calls."""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from corsi.contracts.models import OperatorContext
from corsi.kernel.dispatch.worker import ExecutionUncertain, ProcessExecutor, decode
from corsi.kernel.scheduling import ExecutionRequest
from corsi.kernel.state.state_service import StateService
from corsi.orchestration.capabilities import (
    _build_subprocess_model_config,
    _build_subprocess_trainer_config,
    can_retry_external_worker,
)
from corsi.orchestration.engine.subprocess_common import (
    _cancelled_fn,
    _checkpoint,
    _collect_execution_artifacts,
    _collect_execution_receipt,
    _drive_sync_steps,
    _evaluate_retry,
    _event_context,
    _execution_id,
    _get_executor,
    _is_timeout_result,
    _load_execution,
    _load_latest_receipt,
    _max_retries,
    _raise_subprocess_failure,
    _record_dead_letter,
    _record_retry,
    _record_start,
    _resolve_deadline,
    _save_execution,
    _settle_usage,
    _spec_resource_request,
    _spec_supports_receipt_recovery,
    _validate_resource_request,
    _wall_time,
    _was_blocked_before_launch,
    _wire_context,
)
from corsi.substrate.leasing.probe_spi import ResourceRequest


def _prepare_read_exec(
    kernel: Any,
    key: str,
    spec: Mapping[str, Any],
    *,
    method: str,
    request: Any,
    ctx: OperatorContext,
    role: str,
    slot: str | None = None,
    timeout_s: float,
    snapshot_id: str | None = None,
    ordinal: int = 0,
    resource_request: ResourceRequest | None = None,
) -> tuple[ProcessExecutor, tuple[Any, ...], dict[str, Any]]:
    executor = _get_executor(kernel)
    exec_id = f"{_execution_id(kernel, 'compute', key)}:{ordinal}"
    resolved_resource_request = (
        _validate_resource_request(resource_request)
        if resource_request is not None
        else _spec_resource_request(spec)
    )
    model_cfg = _build_subprocess_model_config(
        kernel,
        role=role,
        key=key,
        snapshot_id=snapshot_id,
        spec_override=spec,
        execution_id=exec_id,
        slot=slot,
    )
    trainer_cfg = _build_subprocess_trainer_config(
        kernel, role=role, key=key, snapshot_id=snapshot_id, execution_id=exec_id
    )
    environment = kernel.component_environment(role) if hasattr(kernel, "component_environment") else None
    event_ctx = _event_context(kernel, key, exec_id)
    args = (exec_id, dict(spec), method, [request, _wire_context(ctx)])
    kwargs: dict[str, Any] = {
        "timeout": timeout_s,
        "deadline": getattr(kernel, "deadline", None),
        "model": model_cfg,
        "trainer": trainer_cfg,
        "state_service": StateService(kernel.run_state, role),
        "cancelled": _cancelled_fn(kernel),
    }
    if resolved_resource_request is not None:
        kwargs["resource_request"] = resolved_resource_request
    if environment:
        kwargs["environment"] = environment
    if event_ctx is not None:
        kwargs["event_context"] = event_ctx
    return executor, args, kwargs


def _finish_read_exec(
    result: Mapping[str, Any],
    *,
    kernel: Any,
    slot: str,
    key: str,
    timeout_s: float,
    started: float,
) -> Any:
    duration_ms = (time.perf_counter() - started) * 1000.0
    if result.get("status") != "completed":
        _raise_subprocess_failure(
            result,
            kernel=kernel,
            op_kind="compute",
            slot=slot,
            key=key,
            timeout_s=timeout_s,
            duration_ms=duration_ms,
        )
    return decode(result["value"])


def execute_read_subprocess(
    kernel: Any,
    key: str,
    spec: Mapping[str, Any],
    *,
    method: str,
    request: Any,
    ctx: OperatorContext,
    role: str,
    slot: str,
    timeout_s: float,
    snapshot_id: str | None = None,
    resource_request: ResourceRequest | None = None,
) -> Any:
    return _drive_sync_steps(
        kernel,
        execute_read_subprocess_steps(
            kernel,
            key,
            spec,
            method=method,
            request=request,
            ctx=ctx,
            role=role,
            slot=slot,
            timeout_s=timeout_s,
            snapshot_id=snapshot_id,
            resource_request=resource_request,
        ),
    )


def execute_read_subprocess_steps(
    kernel: Any,
    key: str,
    spec: Mapping[str, Any],
    *,
    method: str,
    request: Any,
    ctx: OperatorContext,
    role: str,
    slot: str,
    timeout_s: float,
    snapshot_id: str | None = None,
    resource_request: ResourceRequest | None = None,
):
    resolved_resource_request = (
        _validate_resource_request(resource_request)
        if resource_request is not None
        else _spec_resource_request(spec)
    )
    supports_receipt = _spec_supports_receipt_recovery(spec)
    max_ordinal = _max_retries(kernel)
    regular_max_ordinal = max_ordinal
    receipt_max_ordinal = max(max_ordinal, 1) if supports_receipt else max_ordinal
    stage_deadline, timing_missing = _resolve_deadline(kernel, key, timeout_s)
    result: Mapping[str, Any] = {"status": "failed", "reason": "No execution attempt ran"}
    started = time.perf_counter()
    base_exec_id = _execution_id(kernel, "compute", key)
    ordinal = 0
    unlaunched_retries = 0
    while ordinal <= receipt_max_ordinal:
        exec_id = f"{base_exec_id}:{ordinal}"
        prev_exec_id = f"{base_exec_id}:{ordinal - 1}" if ordinal > 0 else exec_id
        latest_receipt = _load_latest_receipt(
            kernel,
            key,
            ordinal - 1 if ordinal > 0 else 0,
            execution_id=prev_exec_id,
        )
        attempt_ctx = replace(ctx, last_receipt=latest_receipt) if latest_receipt is not None else ctx
        executor, args, kwargs = _prepare_read_exec(
            kernel,
            key,
            spec,
            method=method,
            request=request,
            ctx=attempt_ctx,
            role=role,
            slot=slot,
            timeout_s=timeout_s,
            snapshot_id=snapshot_id,
            ordinal=ordinal,
            resource_request=resolved_resource_request,
        )
        if stage_deadline is not None:
            kwargs["deadline"] = stage_deadline
        exec_id = args[0]
        started = time.perf_counter()
        replayed_saved = False
        try:
            saved_exec = _load_execution(kernel, key, ordinal)
            if saved_exec is not None:
                result = saved_exec
                replayed_saved = True
            else:
                journal = getattr(kernel, "journal", None)
                started_rec = (
                    journal.get(f"{key}:start:{ordinal}")
                    if journal is not None and callable(getattr(journal, "get", None))
                    else None
                )
                fresh = started_rec is None
                recovered = executor.recover(exec_id) if callable(getattr(executor, "recover", None)) else None
                if recovered is not None:
                    result = recovered
                elif timing_missing:
                    raise ExecutionUncertain("Stage start time cannot be established")
                elif stage_deadline is not None and _wall_time() >= stage_deadline:
                    raise TimeoutError("Stage deadline reached")
                elif not fresh:
                    result = {
                        "execution_id": exec_id,
                        "status": "failed",
                        "reason": "Launch was not confirmed",
                        "retryable": True,
                    }
                else:
                    _record_start(kernel, key, ordinal, exec_id, args=args[3])
                    _checkpoint(kernel, f"{slot}:started")
                    result = yield ExecutionRequest(args, kwargs)
                _save_execution(kernel, key, ordinal, result, "compute")
        finally:
            _settle_usage(executor, kernel)
            _collect_execution_artifacts(executor, kernel, key, exec_id, ordinal)
            _collect_execution_receipt(kernel, key, ordinal, exec_id)
        if result.get("status") == "completed":
            break
        if timing_missing:
            raise ExecutionUncertain("Stage start time cannot be established")
        if (
            result.get("reason") == "Launch was not confirmed"
            and unlaunched_retries < 2
            and _was_blocked_before_launch(kernel, exec_id)
        ):
            unlaunched_retries += 1
            regular_max_ordinal += 1
            receipt_max_ordinal += 1
            ordinal += 1
            continue
        should_retry, decision_reason, excluded = _evaluate_retry(
            kernel,
            result,
            spec,
            slot=slot,
            role=role,
            ordinal=ordinal,
            max_ordinal=regular_max_ordinal,
            stage_deadline=stage_deadline,
        )
        eligible_for_receipt_retry = not should_retry and supports_receipt and not excluded
        if eligible_for_receipt_retry and ordinal < receipt_max_ordinal:
            has_terminal_flag = bool(
                result.get("fatal") or result.get("cancelled") or result.get("budget_exhausted")
            )
            deadline_exceeded = stage_deadline is not None and _wall_time() >= stage_deadline
            can_recover = (
                not (has_terminal_flag or _cancelled_fn(kernel)() or deadline_exceeded or _is_timeout_result(result))
                and can_retry_external_worker(kernel, slot, role, spec)
            )
            if can_recover and _collect_execution_receipt(kernel, key, ordinal, exec_id) is not None:
                should_retry = True
        if should_retry:
            _record_retry(kernel, key, ordinal, exec_id, slot, result, replayed_saved=replayed_saved)
            ordinal += 1
            continue
        is_stop = result.get("budget_exhausted") or result.get("cancelled") or _cancelled_fn(kernel)()
        if not is_stop and not replayed_saved:
            _record_dead_letter(
                kernel,
                exec_id,
                slot=slot,
                key=key,
                result=result,
                ordinal=ordinal,
                decision_reason=decision_reason,
                excluded=excluded,
            )
        break
    return _finish_read_exec(result, kernel=kernel, slot=slot, key=key, timeout_s=timeout_s, started=started)
