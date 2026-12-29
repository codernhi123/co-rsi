# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Subprocess execution helpers for EditOperator calls."""

from __future__ import annotations

import hashlib
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from corsi.contracts.models import EditReceipt, OperatorContext, Snapshot
from corsi.kernel.dispatch.worker import ExecutionUncertain, ProcessExecutor, decode
from corsi.kernel.scheduling import ExecutionRequest
from corsi.kernel.state.state_service import StateService
from corsi.orchestration.capabilities import _build_subprocess_model_config, _build_subprocess_trainer_config
from corsi.orchestration.engine.subprocess_common import (
    _cancelled_fn,
    _checkpoint,
    _collect_execution_artifacts,
    _drive_sync_steps,
    _evaluate_retry,
    _event_context,
    _execution_id,
    _get_executor,
    _is_coordinator_teardown_cancel,
    _load_execution,
    _max_retries,
    _raise_subprocess_failure,
    _record_dead_letter,
    _record_retry,
    _record_start,
    _resolve_deadline,
    _save_execution,
    _scope_spec_to_dict,
    _settle_usage,
    _wall_time,
    _wire_context,
)
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.storage.snapshot_store import CandidateDirectory


def _release_workspace(kernel: Any, lease_id: str | None) -> None:
    if not lease_id:
        return
    if kernel.snapshots.workspaces.get_lease(lease_id) is None:
        return
    from corsi.kernel.runtime import archive_workspace_artifacts

    kernel.snapshots.release_workspace(
        lease_id,
        archive_callback=lambda ws_dir, lease: archive_workspace_artifacts(kernel.archive, ws_dir, lease),
    )


@dataclass(frozen=True)
class _PreparedEditExec:
    executor: ProcessExecutor
    args: tuple[Any, ...]
    kwargs: dict[str, Any]
    ws_path: Path
    lease_id: str | None
    tmp_ctx: tempfile.TemporaryDirectory[str] | None
    recovered: Mapping[str, Any] | None


def _prepare_edit_exec(
    kernel: Any,
    key: str,
    spec: Mapping[str, Any],
    *,
    parent_snap: Snapshot,
    effective_scope: ScopeGuard,
    workspace_policy: Mapping[str, Any],
    request: Any,
    ctx: OperatorContext,
    slot: str = "optimize",
    timeout_s: float,
    ordinal: int = 0,
    recovered_override: Mapping[str, Any] | None = None,
    saved_completed: bool = False,
) -> _PreparedEditExec:
    executor = _get_executor(kernel)
    exec_id = f"{_execution_id(kernel, 'edit', key)}:{ordinal}"
    recovered = (
        recovered_override
        if recovered_override is not None
        else (executor.recover(exec_id) if callable(getattr(executor, "recover", None)) else None)
    )
    model_cfg = _build_subprocess_model_config(
        kernel,
        role="optimize",
        key=key,
        snapshot_id=parent_snap.snapshot_id,
        spec_override=spec,
        execution_id=exec_id,
        slot=slot,
    )
    trainer_cfg = _build_subprocess_trainer_config(
        kernel,
        role="optimize",
        key=key,
        snapshot_id=parent_snap.snapshot_id,
        execution_id=exec_id,
    )
    scope_dict = _scope_spec_to_dict(effective_scope)
    archive = getattr(kernel, "archive", None)
    use_managed_ws = (
        archive is not None and callable(getattr(kernel.snapshots, "provision_workspace", None))
    )
    lease_id: str | None = None
    tmp_ctx: tempfile.TemporaryDirectory[str] | None = None
    recovered_ok = saved_completed or (recovered is not None and recovered.get("status") == "completed")
    if use_managed_ws:
        lease_id = hashlib.sha256(exec_id.encode("utf-8")).hexdigest()
        existing = kernel.snapshots.workspaces.get_lease(lease_id)
        existing_path = getattr(existing, "path", None) if existing is not None else None
        lease_live = existing is not None and existing.state in ("provisioning", "active", "releasing")
        has_dir = bool(existing_path) and Path(existing_path).is_dir()
        if recovered_ok and lease_live and has_dir:
            ws_path = Path(existing_path)
        elif recovered_ok:
            raise ExecutionUncertain("Completed edit workspace is unavailable for recovery")
        else:
            if lease_live:
                _release_workspace(kernel, lease_id)
            managed = kernel.snapshots.provision_workspace(
                parent_snap,
                effective_scope,
                workspace_parent=Path(archive.directory) / "workspaces",
                lease_id=lease_id,
                execution_id=exec_id,
            )
            ws_path = managed.path
    elif recovered_ok:
        raise ExecutionUncertain("Completed edit workspace is unavailable for recovery")
    else:
        tmp_ctx = tempfile.TemporaryDirectory(prefix="corsi-edit-")
        ws_path = Path(tmp_ctx.name) / "workspace"
        ws_path.mkdir(parents=True, exist_ok=True)
        visible = kernel.snapshots.view(parent_snap, effective_scope)
        for rel_path, content in visible.files.items():
            dest = ws_path / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)

    workspace_payload: dict[str, Any] = {
        "path": str(ws_path),
        "parent_id": parent_snap.snapshot_id,
        "scope": scope_dict,
    }
    if effective_scope.guardrail_globs:
        workspace_payload["guardrail_globs"] = list(effective_scope.guardrail_globs)
    if lease_id is not None:
        workspace_payload["lease_id"] = lease_id
    if workspace_policy:
        workspace_payload["policy"] = dict(workspace_policy)

    kwargs: dict[str, Any] = {
        "timeout": timeout_s,
        "deadline": getattr(kernel, "deadline", None),
        "workspace": workspace_payload,
        "model": model_cfg,
        "trainer": trainer_cfg,
        "state_service": StateService(kernel.run_state, "optimize"),
        "cancelled": _cancelled_fn(kernel),
    }
    environment = kernel.component_environment("optimize") if hasattr(kernel, "component_environment") else None
    event_ctx = _event_context(kernel, key, exec_id)
    session_service = getattr(kernel, "session_service", None)
    if session_service is not None:
        kwargs["session_service"] = session_service
    if environment:
        kwargs["environment"] = environment
    if event_ctx is not None:
        kwargs["event_context"] = event_ctx
    args = (exec_id, dict(spec), "edit", [None, request, _wire_context(ctx)])
    return _PreparedEditExec(
        executor=executor,
        args=args,
        kwargs=kwargs,
        ws_path=ws_path,
        lease_id=lease_id,
        tmp_ctx=tmp_ctx,
        recovered=recovered,
    )


def _extract_tool_artifacts(spec: Mapping[str, Any], artifacts: list[dict[str, Any]]) -> tuple[dict[str, Any], ...]:
    cfg = spec.get("config") if isinstance(spec.get("config"), Mapping) else {}
    if not isinstance(cfg, Mapping) or not cfg.get("benchmark_tools"):
        return ()
    try:
        from corsi.kernel.runtime import operator_class

        if not getattr(operator_class(dict(spec)), "benchmark_tools_for_filter", True):
            return ()
    except (ImportError, KeyError, ValueError, TypeError, AttributeError):
        pass
    return tuple(
        ref
        for ref in artifacts
        if Path(ref["path"]).name.startswith("benchmark-tool-") and Path(ref["path"]).name.endswith("-result.json")
    )


def _finish_edit_exec(
    result: Mapping[str, Any],
    *,
    kernel: Any,
    key: str,
    spec: Mapping[str, Any],
    parent_snap: Snapshot,
    effective_scope: ScopeGuard,
    ws_path: Path,
    lease_id: str | None,
    slot: str,
    timeout_s: float,
    validate_fn: Any,
    started: float,
    artifacts: list[dict[str, Any]] | None = None,
) -> tuple[Any, Any]:
    duration_ms = (time.perf_counter() - started) * 1000.0
    if result.get("status") != "completed":
        _raise_subprocess_failure(
            result,
            kernel=kernel,
            op_kind="edit",
            slot=slot,
            key=key,
            timeout_s=timeout_s,
            duration_ms=duration_ms,
        )
    receipt = decode(result["value"])
    if receipt is None:
        receipt = EditReceipt(summary="")
    tool_artifacts = _extract_tool_artifacts(spec, artifacts or [])
    if tool_artifacts and isinstance(receipt, EditReceipt):
        receipt = replace(receipt, tool_artifacts=tool_artifacts)
    cand_result = kernel.snapshots.create_candidate(
        parent_snap,
        CandidateDirectory(
            ws_path,
            parent_snap.snapshot_id,
            effective_scope,
            lease_id=lease_id,
        ),
        validate=validate_fn,
    )
    return cand_result, receipt


def execute_edit_subprocess(
    kernel: Any,
    key: str,
    spec: Mapping[str, Any],
    *,
    parent_snap: Snapshot,
    effective_scope: ScopeGuard,
    workspace_policy: Mapping[str, Any],
    request: Any,
    ctx: OperatorContext,
    slot: str,
    timeout_s: float,
    validate_fn: Any,
    cleanup_out: list[Any] | None = None,
) -> tuple[Any, Any]:
    return _drive_sync_steps(
        kernel,
        execute_edit_subprocess_steps(
            kernel,
            key,
            spec,
            parent_snap=parent_snap,
            effective_scope=effective_scope,
            workspace_policy=workspace_policy,
            request=request,
            ctx=ctx,
            slot=slot,
            timeout_s=timeout_s,
            validate_fn=validate_fn,
            cleanup_out=cleanup_out,
        ),
    )


def execute_edit_subprocess_steps(
    kernel: Any,
    key: str,
    spec: Mapping[str, Any],
    *,
    parent_snap: Snapshot,
    effective_scope: ScopeGuard,
    workspace_policy: Mapping[str, Any],
    request: Any,
    ctx: OperatorContext,
    slot: str,
    timeout_s: float,
    validate_fn: Any,
    cleanup_out: list[Any] | None = None,
):
    max_ordinal = _max_retries(kernel)
    stage_deadline, timing_missing = _resolve_deadline(kernel, key, timeout_s)
    for ordinal in range(max_ordinal + 1):
        saved_exec = _load_execution(kernel, key, ordinal)
        replayed_saved = saved_exec is not None
        if saved_exec is not None and saved_exec.get("status") != "completed":
            result = saved_exec
            if timing_missing:
                raise ExecutionUncertain("Stage start time cannot be established")
            should_retry, _decision_reason, _excluded = _evaluate_retry(
                kernel,
                result,
                spec,
                slot=slot,
                role="optimize",
                ordinal=ordinal,
                max_ordinal=max_ordinal,
                stage_deadline=stage_deadline,
            )
            if should_retry:
                saved_exec_id = str(result.get("execution_id") or f"{_execution_id(kernel, 'edit', key)}:{ordinal}")
                _record_retry(kernel, key, ordinal, saved_exec_id, slot, result, replayed_saved=replayed_saved)
                continue
            return _finish_edit_exec(
                result,
                kernel=kernel,
                key=key,
                spec=spec,
                parent_snap=parent_snap,
                effective_scope=effective_scope,
                ws_path=Path("."),
                lease_id=None,
                slot=slot,
                timeout_s=timeout_s,
                validate_fn=validate_fn,
                started=time.perf_counter(),
                artifacts=(),
            )
        pre_recovered = None
        if saved_exec is None:
            pre_executor = _get_executor(kernel)
            pre_exec_id = f"{_execution_id(kernel, 'edit', key)}:{ordinal}"
            journal = getattr(kernel, "journal", None)
            started_rec = (
                journal.get(f"{key}:start:{ordinal}")
                if journal is not None and callable(getattr(journal, "get", None))
                else None
            )
            fresh = started_rec is None
            pre_recovered = (
                pre_executor.recover(pre_exec_id)
                if callable(getattr(pre_executor, "recover", None))
                else None
            )
            if not fresh and pre_recovered is None:
                if timing_missing:
                    raise ExecutionUncertain("Stage start time cannot be established")
                if stage_deadline is not None and _wall_time() >= stage_deadline:
                    raise TimeoutError("Stage deadline reached")
                result = {
                    "execution_id": pre_exec_id,
                    "status": "failed",
                    "reason": "Launch was not confirmed",
                    "retryable": True,
                }
                _save_execution(kernel, key, ordinal, result, "edit")
                if timing_missing:
                    raise ExecutionUncertain("Stage start time cannot be established")
                should_retry, decision_reason, excluded = _evaluate_retry(
                    kernel,
                    result,
                    spec,
                    slot=slot,
                    role="optimize",
                    ordinal=ordinal,
                    max_ordinal=max_ordinal,
                    stage_deadline=stage_deadline,
                )
                if should_retry:
                    _record_retry(kernel, key, ordinal, pre_exec_id, slot, result, replayed_saved=False)
                    continue
                is_stop = result.get("budget_exhausted") or result.get("cancelled") or _cancelled_fn(kernel)()
                if not is_stop:
                    _record_dead_letter(
                        kernel,
                        pre_exec_id,
                        slot=slot,
                        key=key,
                        result=result,
                        ordinal=ordinal,
                        decision_reason=decision_reason,
                        excluded=excluded,
                    )
                return _finish_edit_exec(
                    result,
                    kernel=kernel,
                    key=key,
                    spec=spec,
                    parent_snap=parent_snap,
                    effective_scope=effective_scope,
                    ws_path=Path("."),
                    lease_id=None,
                    slot=slot,
                    timeout_s=timeout_s,
                    validate_fn=validate_fn,
                    started=time.perf_counter(),
                    artifacts=(),
                )
        prep = _prepare_edit_exec(
            kernel,
            key,
            spec,
            parent_snap=parent_snap,
            effective_scope=effective_scope,
            workspace_policy=workspace_policy,
            request=request,
            ctx=ctx,
            slot=slot,
            timeout_s=timeout_s,
            ordinal=ordinal,
            recovered_override=pre_recovered,
            saved_completed=saved_exec is not None,
        )
        executor = prep.executor
        args = prep.args
        kwargs = prep.kwargs
        ws_path = prep.ws_path
        lease_id = prep.lease_id
        tmp_ctx = prep.tmp_ctx
        recovered = prep.recovered
        if stage_deadline is not None:
            kwargs["deadline"] = stage_deadline
        exec_id = args[0]
        started = time.perf_counter()
        uncertain = False
        keep_workspace = False
        handoff_cleanup = False
        artifacts: tuple[dict[str, str], ...] = ()

        def _cleanup_ws(_lease_id=lease_id, _tmp_ctx=tmp_ctx) -> None:
            if _lease_id is not None:
                _release_workspace(kernel, _lease_id)
            if _tmp_ctx is not None:
                _tmp_ctx.cleanup()

        try:
            if saved_exec is not None:
                result = saved_exec
            elif recovered is not None:
                result = recovered
                _save_execution(kernel, key, ordinal, result, "edit")
            else:
                if timing_missing:
                    raise ExecutionUncertain("Stage start time cannot be established")
                if stage_deadline is not None and _wall_time() >= stage_deadline:
                    raise TimeoutError("Stage deadline reached")
                _record_start(kernel, key, ordinal, exec_id, workspace=kwargs.get("workspace"), args=args[3])
                _checkpoint(kernel, f"{slot}:started")
                result = yield ExecutionRequest(args, kwargs)
                if _is_coordinator_teardown_cancel(kernel, result):
                    keep_workspace = True
                _save_execution(kernel, key, ordinal, result, "edit")
            if result.get("status") != "completed":
                if timing_missing:
                    raise ExecutionUncertain("Stage start time cannot be established")
                should_retry, decision_reason, excluded = _evaluate_retry(
                    kernel,
                    result,
                    spec,
                    slot=slot,
                    role="optimize",
                    ordinal=ordinal,
                    max_ordinal=max_ordinal,
                    stage_deadline=stage_deadline,
                )
                if should_retry:
                    _record_retry(kernel, key, ordinal, exec_id, slot, result, replayed_saved=replayed_saved)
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
            artifacts = _collect_execution_artifacts(executor, kernel, key, exec_id, ordinal)
            finished = _finish_edit_exec(
                result,
                kernel=kernel,
                key=key,
                spec=spec,
                parent_snap=parent_snap,
                effective_scope=effective_scope,
                ws_path=ws_path,
                lease_id=lease_id,
                slot=slot,
                timeout_s=timeout_s,
                validate_fn=validate_fn,
                started=started,
                artifacts=artifacts,
            )
            if cleanup_out is not None and result.get("status") == "completed":
                cleanup_out.append(_cleanup_ws)
                handoff_cleanup = True
            return finished
        except ExecutionUncertain:
            uncertain = True
            keep_workspace = True
            raise
        except GeneratorExit:
            keep_workspace = True
            raise
        finally:
            _settle_usage(executor, kernel)
            if not uncertain:
                if not artifacts:
                    _collect_execution_artifacts(executor, kernel, key, exec_id, ordinal)
                if not handoff_cleanup and not keep_workspace:
                    _cleanup_ws()
    raise RuntimeError("Edit subprocess retry loop terminated without a result")
