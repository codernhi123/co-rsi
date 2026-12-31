# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared ProcessExecutor subprocess helpers for orthogonal primitives."""

from __future__ import annotations

import hashlib
import json
import math
import time
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from corsi.contracts.interfaces import InvalidInsightError, StatePermissionError
from corsi.contracts.models import OperatorContext
from corsi.contracts.validation import (
    InvalidEvaluationResult,
    InvalidOperatorOutput,
    OperatorConfigurationError,
)
from corsi.kernel.dispatch.worker import ExecutionFailed, ProcessExecutor, encode
from corsi.kernel.dispatch.worker_model import collect_usage
from corsi.orchestration.capabilities import can_retry_external_worker
from corsi.substrate.leasing.probe_spi import ResourceRequest
from corsi.substrate.metering.llm_meter import BudgetExhausted
from corsi.substrate.storage._archive_storage import durable_publish, encode_json, ensure_directory
from corsi.substrate.storage.scope_guard import ScopeGuard


def _get_executor(kernel: Any) -> ProcessExecutor:
    existing = getattr(kernel, "executor", None)
    if existing is not None:
        return existing
    archive = getattr(kernel, "archive", None)
    if archive is None:
        raise RuntimeError("Subprocess execution requires either kernel.executor or kernel.archive")
    return ProcessExecutor(Path(archive.directory) / "executions", events=getattr(kernel, "events", None))


def _wire_context(ctx: OperatorContext) -> OperatorContext:
    return replace(
        ctx,
        state=None,
        llm=None,
        models={},
        agent=None,
        trainer=None,
        model_catalog=None,
        record=None,
        save_receipt=None,
    )


def _checkpoint(kernel: Any, label: str) -> None:
    cb = getattr(kernel, "checkpoint", None)
    if callable(cb):
        cb(label)


def _load_execution(kernel: Any, key: str, ordinal: int) -> Mapping[str, Any] | None:
    journal = getattr(kernel, "journal", None)
    if journal is None or not callable(getattr(journal, "get", None)):
        return None
    saved = journal.get(f"{key}:execution:{ordinal}")
    return saved if isinstance(saved, Mapping) else None


def _wall_time() -> float:
    from corsi.kernel import runtime as kernel_runtime

    return float(kernel_runtime.time.time())


def _is_coordinator_teardown_cancel(kernel: Any, result: Mapping[str, Any]) -> bool:
    if not result.get("cancelled"):
        return False
    coordinator = getattr(kernel, "coordinator", None)
    cancel_token = getattr(coordinator, "cancel_token", None)
    return getattr(cancel_token, "reason", None) == "coordinator_closed"


def _resolve_spec_class(spec: Mapping[str, Any]) -> type | None:
    try:
        from corsi.kernel.runtime import operator_class

        return operator_class(dict(spec))
    except (ImportError, KeyError, ValueError, TypeError, AttributeError):
        return None


def _is_timeout_result(result: Mapping[str, Any]) -> bool:
    if result.get("timed_out") or result.get("timeout_cause"):
        return True
    if result.get("failure_kind") == "TimeoutError":
        return True
    reason = str(result.get("reason") or "")
    termination = (result.get("execution") or {}).get("termination_reason")
    timeout_states = ("timeout", "timed_out")
    return (
        result.get("status") in timeout_states
        or reason in timeout_states
        or termination in timeout_states
        or "exceeded its time limit" in reason
    )


def _spec_retry_safe(spec: Mapping[str, Any]) -> bool:
    if "retry_safe" in spec:
        return bool(spec["retry_safe"])
    op_cls = _resolve_spec_class(spec)
    if op_cls is None:
        return False
    configured = getattr(op_cls, "configured_retry_safe", None)
    if callable(configured):
        return bool(configured(spec.get("config") or {}))
    return bool(getattr(op_cls, "retry_safe", False))


def _spec_supports_receipt_recovery(spec_or_op: Any) -> bool:
    if isinstance(spec_or_op, Mapping):
        if "supports_receipt_recovery" in spec_or_op:
            return bool(spec_or_op["supports_receipt_recovery"])
        op_cls = _resolve_spec_class(spec_or_op)
        return bool(getattr(op_cls, "supports_receipt_recovery", False)) if op_cls is not None else False
    return bool(getattr(spec_or_op, "supports_receipt_recovery", False))


def _spec_resource_request(spec_or_op: Any) -> ResourceRequest | None:
    if isinstance(spec_or_op, Mapping):
        if "resource_request" in spec_or_op:
            return _validate_resource_request(spec_or_op["resource_request"])
        op_cls = _resolve_spec_class(spec_or_op)
        if op_cls is None:
            return None
        return _validate_resource_request(getattr(op_cls, "resource_request", None))
    return _validate_resource_request(getattr(spec_or_op, "resource_request", None))


def _validate_resource_request(resource_request: Any) -> ResourceRequest | None:
    if resource_request is None:
        return None
    if not isinstance(resource_request, ResourceRequest):
        raise TypeError(
            f"resource_request must be None or ResourceRequest, got {type(resource_request).__name__}"
        )
    return resource_request


def _execution_dir(kernel: Any, execution_id: str) -> Path | None:
    executor = getattr(kernel, "executor", None)
    exec_root = getattr(executor, "directory", None)
    if exec_root is None:
        archive = getattr(kernel, "archive", None)
        archive_dir = getattr(archive, "directory", None)
        if archive_dir is None:
            return None
        exec_root = Path(archive_dir) / "executions"
    return Path(exec_root) / hashlib.sha256(execution_id.encode()).hexdigest()


def _read_receipt_file(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError, TypeError):
        return None
    return dict(data) if isinstance(data, Mapping) else None


def _receipt_archive_path(kernel: Any, key: str, ordinal: int) -> Path | None:
    archive = getattr(kernel, "archive", None)
    archive_dir = getattr(archive, "directory", None)
    if archive_dir is None:
        return None
    digest = hashlib.sha256(f"{key}:receipt:{ordinal}".encode()).hexdigest()
    return Path(archive_dir) / "receipts" / f"{digest}.json"


def _write_receipt_archive(kernel: Any, key: str, ordinal: int, receipt: Mapping[str, Any]) -> None:
    archive_path = _receipt_archive_path(kernel, key, ordinal)
    if archive_path is None:
        return
    ensure_directory(archive_path.parent)
    durable_publish(archive_path, encode_json(dict(receipt)), replace=True)


def _read_receipt_for_ordinal(kernel: Any, key: str, base_exec_id: str, ordinal: int) -> dict[str, Any] | None:
    exec_path = _execution_dir(kernel, f"{base_exec_id}:{ordinal}")
    if exec_path is not None:
        receipt = _read_receipt_file(exec_path / "receipt.json")
        if receipt is not None:
            return receipt
    archive_path = _receipt_archive_path(kernel, key, ordinal)
    if archive_path is not None:
        receipt = _read_receipt_file(archive_path)
        if receipt is not None:
            return receipt
    journal = getattr(kernel, "journal", None)
    if journal is not None and callable(getattr(journal, "get", None)):
        saved = journal.get(f"{key}:receipt:{ordinal}")
        if isinstance(saved, Mapping):
            return dict(saved)
    return None


def _collect_execution_receipt(kernel: Any, key: str, ordinal: int, execution_id: str) -> dict[str, Any] | None:
    journal = getattr(kernel, "journal", None)
    receipt_key = f"{key}:receipt:{ordinal}"
    exec_path = _execution_dir(kernel, execution_id)
    receipt = _read_receipt_file(exec_path / "receipt.json") if exec_path is not None else None
    if receipt is not None:
        _write_receipt_archive(kernel, key, ordinal, receipt)
        if journal is not None and callable(getattr(journal, "get", None)) and callable(getattr(journal, "put", None)):
            if journal.get(receipt_key) is None:
                journal.put(receipt_key, receipt)
        return receipt
    archive_path = _receipt_archive_path(kernel, key, ordinal)
    if archive_path is not None:
        archived = _read_receipt_file(archive_path)
        if archived is not None:
            return archived
    if journal is not None and callable(getattr(journal, "get", None)):
        saved = journal.get(receipt_key)
        if isinstance(saved, Mapping):
            return dict(saved)
    return None


def _load_latest_receipt(
    kernel: Any,
    key: str,
    max_ordinal: int,
    execution_id: str | None = None,
) -> dict[str, Any] | None:
    if execution_id is not None:
        exec_path = _execution_dir(kernel, execution_id)
        if exec_path is not None:
            receipt = _read_receipt_file(exec_path / "receipt.json")
            if receipt is not None:
                return receipt
    base_exec_id = _execution_id(kernel, "compute", key)
    for ordinal in range(max_ordinal, -1, -1):
        receipt = _read_receipt_for_ordinal(kernel, key, base_exec_id, ordinal)
        if receipt is not None:
            return receipt
    return None


def _was_blocked_before_launch(kernel: Any, execution_id: str) -> bool:
    """Return True when the scheduling ledger proves work waited before spawning a process."""
    ledger = getattr(kernel, "scheduling_ledger", None)
    get_execution = getattr(ledger, "get_execution", None) if ledger is not None else None
    if not callable(get_execution):
        return False
    row = get_execution(execution_id)
    if not isinstance(row, Mapping) or row.get("remote_ref") is not None:
        return False
    state = row.get("state")
    if state == "Queued":
        return True
    if state == "Acquiring" and bool(row.get("wait_reason")):
        return True
    return state == "Cancelled" and row.get("error_reason") == "reconciled_unlaunched_on_startup"


def _save_execution(kernel: Any, key: str, ordinal: int, result: Mapping[str, Any], op_kind: str) -> None:
    if _is_coordinator_teardown_cancel(kernel, result):
        return
    journal = getattr(kernel, "journal", None)
    if journal is not None and callable(getattr(journal, "get", None)) and callable(getattr(journal, "put", None)):
        exec_key = f"{key}:execution:{ordinal}"
        if journal.get(exec_key) is None:
            journal.put(exec_key, dict(result))
    _checkpoint(kernel, f"{op_kind}:saved")


def _cancelled_fn(kernel: Any):
    coordinator = getattr(kernel, "coordinator", None)
    coord_fn = getattr(coordinator, "cancellation_requested", None) if coordinator is not None else None
    kernel_fn = getattr(kernel, "cancelled", None)
    if not callable(coord_fn) and not callable(kernel_fn):
        return lambda: False
    return lambda: bool((callable(kernel_fn) and kernel_fn()) or (callable(coord_fn) and coord_fn()))


def _scope_spec_to_dict(scope: ScopeGuard) -> dict[str, Any]:
    spec = scope.spec
    return {
        "editable_globs": list(spec.editable_globs),
        "readonly_globs": list(spec.readonly_globs),
        "no_access_globs": list(spec.no_access_globs),
        "allow_executable_agent_config": list(spec.allow_executable_agent_config),
    }


def _execution_id(kernel: Any, op_kind: str, key: str) -> str:
    del op_kind
    archive = getattr(kernel, "archive", None)
    run_id = archive.run_id if archive is not None else "ephemeral"
    return f"{run_id}:{key}"


def _drive_sync_steps(kernel: Any, steps: Any) -> Any:
    """Synchronously drive an ExecutionRequest-yielding generator using kernel's executor."""
    try:
        req = next(steps)
    except StopIteration as completed:
        return completed.value
    executor = _get_executor(kernel)
    while True:
        try:
            res = executor.execute(*req.args, **req.kwargs)
        except BaseException as exc:
            try:
                req = steps.throw(exc)
            except StopIteration as completed:
                return completed.value
        else:
            try:
                req = steps.send(res)
            except StopIteration as completed:
                return completed.value


def _raise_subprocess_failure(
    result: Mapping[str, Any],
    *,
    kernel: Any,
    op_kind: str,
    slot: str,
    key: str,
    timeout_s: float,
    duration_ms: float,
) -> None:
    if result.get("budget_exhausted"):
        raise BudgetExhausted("budget_exhausted")
    cancelled = _cancelled_fn(kernel)
    if result.get("cancelled") or cancelled():
        raise BudgetExhausted("cancelled")
    reason = str(result.get("reason") or "")
    failure_kind = result.get("failure_kind")
    if _is_timeout_result(result):
        kernel.hooks.emit_event(
            kernel.events,
            op_kind=op_kind,
            slot=slot,
            key=key,
            status="timeout",
            duration_ms=duration_ms,
            extra={**kernel.hooks.attribution(op_kind, slot), "timeout_s": timeout_s},
        )
        raise TimeoutError(reason or f"Operation timed out after {timeout_s}s")
    if failure_kind == "StatePermissionError":
        raise StatePermissionError(reason)
    if failure_kind == "ScopeViolation":
        from corsi.substrate.storage.snapshot_store import ScopeViolation

        raw_paths = result.get("paths")
        paths = tuple(raw_paths) if isinstance(raw_paths, (list, tuple)) else ((reason,) if reason else ())
        raw_unmanaged = result.get("unmanaged_paths")
        unmanaged = tuple(raw_unmanaged) if isinstance(raw_unmanaged, (list, tuple)) else ()
        raise ScopeViolation(paths, violations=(), unmanaged_paths=unmanaged)
    if failure_kind == "InvalidOperatorOutput":
        raise InvalidOperatorOutput(reason)
    if failure_kind == "InvalidEvaluationResult":
        raise InvalidEvaluationResult(reason)
    if failure_kind == "OperatorConfigurationError":
        raise OperatorConfigurationError(reason)
    if failure_kind == "InvalidInsightError":
        raise InvalidInsightError(reason)
    raise ExecutionFailed(dict(result))


def _settle_usage(executor: ProcessExecutor, kernel: Any) -> None:
    meter = getattr(kernel, "meter", None)
    archive = getattr(kernel, "archive", None)
    if meter is not None and archive is not None:
        collect_usage(executor, archive, meter)


def _event_context(kernel: Any, key: str, exec_id: str) -> dict[str, Any] | None:
    archive = getattr(kernel, "archive", None)
    if archive is None:
        return None
    run_id = archive.run_id
    return {
        "run_id": run_id,
        "call_id": key,
        "attempt_id": key.split(":", 1)[0],
        "execution_id": exec_id,
        "trace_id": hashlib.sha256(run_id.encode()).hexdigest()[:32],
        "span_id": hashlib.sha256(exec_id.encode()).hexdigest()[:16],
        "parent_span_id": hashlib.sha256(key.encode()).hexdigest()[:16],
    }


def _collect_execution_artifacts(
    executor: ProcessExecutor, kernel: Any, key: str, exec_id: str, ordinal: int
) -> list[dict[str, Any]]:
    archive = getattr(kernel, "archive", None)
    journal = getattr(kernel, "journal", None)
    exec_dir = getattr(executor, "directory", None)
    if archive is None or journal is None or exec_dir is None:
        return []
    from corsi.substrate.storage._archive_storage import artifact_digest

    exec_path = Path(exec_dir) / hashlib.sha256(exec_id.encode()).hexdigest()
    art_dir = exec_path / "artifacts"
    if not art_dir.is_dir():
        return []
    artifacts = [
        {
            "path": path.relative_to(archive.directory).as_posix(),
            "sha256": artifact_digest(archive.directory, path.relative_to(archive.directory).as_posix()),
        }
        for path in sorted(art_dir.glob("*.json"))
    ]
    if artifacts:
        journal.event(
            f"{key}:artifacts:{ordinal}",
            "runtime_recorded",
            artifacts=artifacts,
            metadata={"call_id": key, "execution_id": exec_id},
        )
    return artifacts


def _resolve_deadline(kernel: Any, key: str, timeout_s: float) -> tuple[float | None, bool]:
    """Return ``(stage_deadline, timing_missing)`` using durable journal state."""
    journal = getattr(kernel, "journal", None)
    run_deadline = getattr(kernel, "deadline", None)
    if journal is None or not callable(getattr(journal, "get", None)):
        return (float(run_deadline) if run_deadline is not None else None), False
    timing = journal.get(f"{key}:deadline")
    if isinstance(timing, Mapping) and "deadline" in timing:
        return timing["deadline"], False
    previous = journal.get(f"{key}:start:0")
    started_at = _wall_time() if previous is None else (
        previous.get("started_at") if isinstance(previous, Mapping) else None
    )
    if type(started_at) not in (int, float) or not math.isfinite(started_at) or started_at <= 0:
        return None, True
    effective = min(started_at + timeout_s, run_deadline if run_deadline is not None else math.inf)
    put = getattr(journal, "put", None)
    if callable(put):
        put(
            f"{key}:deadline",
            {
                "started_at": started_at,
                "effective_timeout": timeout_s,
                "deadline": effective,
            },
        )
    return effective, False


def _record_start(
    kernel: Any,
    key: str,
    ordinal: int,
    exec_id: str,
    workspace: Any = None,
    args: Any = None,
) -> None:
    journal = getattr(kernel, "journal", None)
    if journal is None or not callable(getattr(journal, "get", None)):
        return
    start_key = f"{key}:start:{ordinal}"
    if journal.get(start_key) is not None:
        return
    put = getattr(journal, "put", None)
    if callable(put):
        record: dict[str, Any] = {
            "execution_id": exec_id,
            "ordinal": ordinal,
            "started_at": _wall_time(),
            "workspace": workspace,
        }
        if args is not None:
            record["args"] = encode(args)
        put(start_key, record)


def _record_dead_letter(
    kernel: Any,
    exec_id: str,
    *,
    slot: str,
    key: str,
    result: Mapping[str, Any],
    ordinal: int,
    decision_reason: str,
    excluded: bool,
) -> None:
    ledger = getattr(kernel, "scheduling_ledger", None)
    archive = getattr(kernel, "archive", None)
    if ledger is None or archive is None or not callable(getattr(ledger, "record_dead_letter", None)):
        return
    ledger.record_dead_letter(
        exec_id,
        archive.run_id,
        failure_kind=str(result.get("failure_kind") or result.get("status") or "ExecutionFailed"),
        reason=str(result.get("reason") or decision_reason or "execution failed"),
        retryable=bool(result.get("retryable", False)) and not excluded,
        attempts=ordinal + 1,
        payload={
            "stage": slot,
            "call_key": key,
            "decision_reason": decision_reason,
        },
    )


def _sleep_backoff(kernel: Any, backoff_sec: float, stage_deadline: float | None) -> None:
    remaining = backoff_sec
    if stage_deadline is not None:
        remaining = min(remaining, max(0.0, stage_deadline - _wall_time()))
    cancel_fn = _cancelled_fn(kernel)
    deadline = time.monotonic() + remaining
    while time.monotonic() < deadline:
        if cancel_fn():
            return
        time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))


def _evaluate_retry(
    kernel: Any,
    result: Mapping[str, Any],
    spec: Mapping[str, Any],
    *,
    slot: str,
    role: str,
    ordinal: int,
    max_ordinal: int,
    stage_deadline: float | None,
) -> tuple[bool, str, bool]:
    has_terminal_flag = bool(result.get("fatal") or result.get("cancelled") or result.get("budget_exhausted"))
    if has_terminal_flag or _cancelled_fn(kernel)():
        return False, "terminal_flag", True
    term_reason = (result.get("execution") or {}).get("termination_reason")
    reason_text = str(result.get("reason") or "")
    if _is_timeout_result(result):
        return False, "timeout", True
    coordinator = getattr(kernel, "coordinator", None)
    retry_policy = getattr(coordinator, "retry_policy", None) if coordinator is not None else None
    decision_reason = reason_text or str(result.get("status") or "failed")
    excluded = False
    policy_retryable = False
    backoff_sec = 0.0
    if retry_policy is not None and callable(getattr(retry_policy, "classify_result", None)):
        decision = retry_policy.classify_result(result, attempt=ordinal)
        decision_reason = decision.reason
        excluded = decision.reason.startswith("excluded:") or decision.reason == "working_limit"
        policy_retryable = bool(decision.retryable)
        backoff_sec = float(getattr(decision, "backoff_sec", 0.0) or 0.0)
    retry_allowed = (
        not excluded
        and (term_reason == "scheduler_exited" or bool(result.get("retryable")) or policy_retryable)
        and _spec_retry_safe(spec)
        and can_retry_external_worker(kernel, slot, role, spec)
    )
    if retry_allowed and ordinal < max_ordinal:
        if stage_deadline is None or _wall_time() < stage_deadline:
            if backoff_sec > 0:
                _sleep_backoff(kernel, backoff_sec, stage_deadline)
                if _cancelled_fn(kernel)() or (stage_deadline is not None and _wall_time() >= stage_deadline):
                    return False, decision_reason, excluded
            return True, decision_reason, excluded
    return False, decision_reason, excluded


def _max_retries(kernel: Any) -> int:
    cfg = getattr(kernel, "config", None) or {}
    raw = cfg.get("max_retries", 0)
    return max(0, int(raw)) if isinstance(raw, int) else 0


def _record_retry(
    kernel: Any,
    key: str,
    ordinal: int,
    exec_id: str,
    slot: str,
    result: Mapping[str, Any],
    *,
    replayed_saved: bool = False,
) -> None:
    from corsi.substrate.telemetry.runtime_logging import emit

    recorded = False
    journal = getattr(kernel, "journal", None)
    has_journal = journal is not None and callable(getattr(journal, "get", None))
    if has_journal and callable(getattr(journal, "put", None)):
        recovery_key = f"{key}:recovery:{ordinal}"
        if journal.get(recovery_key) is None and journal.get(f"{key}:start:{ordinal + 1}") is None:
            journal.put(
                recovery_key,
                {
                    "previous_execution_id": exec_id,
                    "next_ordinal": ordinal + 1,
                    "reason": result.get("reason"),
                    "decided_at": _wall_time(),
                },
            )
            recorded = True
    if recorded or not replayed_saved:
        emit(
            "stage_retry",
            attempt_id=key.split(":", 1)[0],
            stage=slot,
            execution_id=exec_id,
            ordinal=ordinal,
            next_ordinal=ordinal + 1,
            reason=result.get("reason"),
        )
