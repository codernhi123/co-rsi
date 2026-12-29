# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""EditOperator preparation, execution, and run_edit helpers."""

from __future__ import annotations

import contextlib
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from corsi.contracts.models import EditReceipt, FileAccess, ScopeSpec, Snapshot
from corsi.kernel.dispatch.worker import encode
from corsi.orchestration.capabilities import (
    _build_operator_context,
    _commit_slot_state_if_present,
    _derive_operator_spec,
    flush_in_process_artifacts,
    in_parallel_batch,
    resolve_artifact_value,
)
from corsi.orchestration.engine.call_records import (
    _DETERMINISTIC_CALL_ERRORS,
    _check_not_cancelled,
    _checkpoint,
    _extract_artifact_refs,
    _invoke_edit_operator,
    _load_cached,
    _record_call_identity,
    _record_failure_terminal,
    _record_reused_event,
    _replay_terminal_failure,
    _save_call_terminal,
    _store_cached,
    _validate_call_key,
)
from corsi.orchestration.engine.compute import _wrap_in_process_error
from corsi.orchestration.engine.subprocess_common import _drive_sync_steps
from corsi.orchestration.engine.subprocess_edit import execute_edit_subprocess_steps
from corsi.substrate.metering.llm_meter import BudgetExhausted
from corsi.substrate.storage.scope_guard import ScopeGuard, _pattern_probes, validate_subscope_containment
from corsi.substrate.storage.snapshot_store import CandidateDirectory


def _scope_spec_to_rule_dict(spec: ScopeSpec) -> dict[str, Any]:
    return {
        "editable": list(spec.editable_globs),
        "readonly": list(spec.readonly_globs),
        "no_access": list(spec.no_access_globs),
        "allow_executable_agent_config": list(spec.allow_executable_agent_config),
    }


def _validate_scope_override(run_scope: ScopeGuard, override: ScopeSpec, base_snapshot: Snapshot) -> ScopeGuard:
    validate_subscope_containment(
        _scope_spec_to_rule_dict(override),
        _scope_spec_to_rule_dict(run_scope.spec),
    )
    for pattern in override.readonly_globs:
        for probe in _pattern_probes(pattern):
            resolved = run_scope.resolve(probe)
            if resolved in (FileAccess.NO_ACCESS, FileAccess.HIDDEN):
                raise ValueError(
                    f"scope_override cannot expose forbidden path via readonly glob {pattern!r} "
                    f"(resolves to {resolved.value!r} on {probe!r})"
                )
    merged_spec = ScopeSpec(
        editable_globs=override.editable_globs,
        readonly_globs=override.readonly_globs,
        no_access_globs=tuple(sorted(set(override.no_access_globs) | set(run_scope.spec.no_access_globs))),
        allow_executable_agent_config=override.allow_executable_agent_config,
    )
    override_guard = ScopeGuard(merged_spec, guardrail_globs=run_scope.guardrail_globs)
    for path in base_snapshot.files:
        root_access = run_scope.resolve(path)
        override_access = override_guard.resolve(path)
        if override_access == FileAccess.EDITABLE and root_access != FileAccess.EDITABLE:
            raise ValueError(f"scope_override cannot widen editable access for {path!r}")
        if override_access != FileAccess.NO_ACCESS and root_access in (FileAccess.NO_ACCESS, FileAccess.HIDDEN):
            raise ValueError(f"scope_override cannot expose forbidden path {path!r}")
    return override_guard


@dataclass(frozen=True)
class _PreparedEditCall:
    editor: Any
    spec_input: dict[str, Any] | None
    parent_snap: Snapshot
    effective_scope: ScopeGuard
    request: Any
    ctx: Any
    policy: Mapping[str, Any]
    validator: Any
    validate_fn: Any
    timeout_s: float
    artifact_collector: list[dict[str, str]]


def _prepare_edit(
    kernel: Any,
    key: str,
    base_snapshot: str,
    editor: Any,
    *,
    request: Any,
    scope_override: ScopeSpec | None,
    slot: str,
    config_override: Mapping[str, Any] | None,
) -> _PreparedEditCall:
    spec_input = dict(editor) if isinstance(editor, Mapping) else None
    if spec_input is not None:
        from corsi.kernel.evaluation.managed import construct

        editor = construct(spec_input)
    timeout_s = kernel.hooks.resolve_timeout("edit", slot)
    parent_snap = kernel.snapshots.load(base_snapshot)
    effective_scope = (
        _validate_scope_override(kernel.scope, scope_override, parent_snap)
        if scope_override is not None
        else kernel.scope
    )
    request = resolve_artifact_value(kernel, key, request, name="request")
    include_caps = getattr(editor, "execution_mode", "subprocess") != "subprocess"
    artifact_collector: list[dict[str, str]] = []
    ctx = _build_operator_context(
        kernel,
        key,
        role="optimize",
        slot=slot,
        config_override=config_override,
        snapshot_id=base_snapshot,
        include_capabilities=include_caps,
        scope_spec=effective_scope.spec,
        artifact_collector=artifact_collector,
        operator=editor,
    )
    op_spec = (getattr(kernel, "operators", None) or {}).get(slot)
    workspace_policy = op_spec.get("workspace") if isinstance(op_spec, Mapping) else None
    policy = workspace_policy if isinstance(workspace_policy, Mapping) else {}
    validator = None
    if policy.get("resource_validator"):
        from corsi.harness.registry import resource_validator

        validator = resource_validator(policy["resource_validator"])
    has_res_validator = getattr(kernel, "validate_candidate", None) is not None and callable(
        getattr(kernel, "validate_candidate_resources", None)
    )
    if scope_override is not None or has_res_validator:
        def _validate_all(files):
            if scope_override is not None and getattr(kernel, "scope", None) is not None:
                from corsi.substrate.storage.snapshot_store import ScopeViolation, actual_diff

                before_vis = {
                    p: parent_snap.files[p] for p in kernel.scope.visible_paths(parent_snap.files, warn=False)
                }
                after_vis = {p: files[p] for p in kernel.scope.visible_paths(files, warn=False)}
                root_violations = kernel.scope.violations(actual_diff(before_vis, after_vis))
                if root_violations:
                    raise ScopeViolation(
                        tuple(v.path for v in root_violations),
                        violations=root_violations,
                        unmanaged_paths=(),
                    )
            if has_res_validator:
                kernel.validate_candidate_resources(files)

        validate_fn: Any = _validate_all
    else:
        validate_fn = None
    return _PreparedEditCall(
        editor=editor,
        spec_input=spec_input,
        parent_snap=parent_snap,
        effective_scope=effective_scope,
        request=request,
        ctx=ctx,
        policy=policy,
        validator=validator,
        validate_fn=validate_fn,
        timeout_s=timeout_s,
        artifact_collector=artifact_collector,
    )


def _edit_in_process(
    kernel: Any,
    editor: Any,
    parent_snap: Snapshot,
    effective_scope: ScopeGuard,
    policy: Mapping[str, Any],
    validator: Any,
    validate_fn: Any,
    request: Any,
    ctx: Any,
) -> tuple[Any, Any]:
    with tempfile.TemporaryDirectory(prefix="corsi-edit-") as tmp_dir:
        tmp_path = Path(tmp_dir) / "workspace"
        tmp_path.mkdir(parents=True, exist_ok=True)
        visible = kernel.snapshots.view(parent_snap, effective_scope)
        for rel_path, content in visible.files.items():
            dest = tmp_path / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
        workspace = CandidateDirectory(
            tmp_path,
            parent_snap.snapshot_id,
            effective_scope,
            max_operations=policy.get("max_operations"),
            resource_validator=validator,
        )
        receipt = _invoke_edit_operator(editor, workspace, request, ctx)
        if receipt is None:
            receipt = EditReceipt(summary="")
        cand_result = kernel.snapshots.create_candidate(parent_snap, workspace, validate=validate_fn)
    return cand_result, receipt


def _finalize_edit(
    kernel: Any,
    key: str,
    cache_key: str,
    parent_snap: Snapshot,
    cand_result: Any,
    receipt: Any,
    *,
    base_snapshot: str,
    origin_parent_id: str | None,
    request: Any,
    slot: str,
    timeout_s: float,
    started: float,
    label: str | None,
) -> tuple[Snapshot, Any]:
    if cand_result.snapshot is None:
        _commit_slot_state_if_present(kernel, slot, key, receipt, role="optimize")
        receipt = EditReceipt(
            summary="No actual diff",
            changed_paths=(),
            tool_artifacts=tuple(getattr(receipt, "tool_artifacts", ()) or ()),
        )
        _checkpoint(kernel, f"{slot}:result")
        _store_cached(kernel, cache_key, (parent_snap.snapshot_id, receipt))
        _checkpoint(kernel, f"{slot}:saved")
        _checkpoint(kernel, "call:completed")
        _save_call_terminal(
            kernel,
            key,
            "completed",
            value=encode({"snapshot_id": parent_snap.snapshot_id}),
            stage=slot,
            op_kind="edit",
        )
        _checkpoint(kernel, f"{slot}:committed")
        _checkpoint(kernel, "call:committed")
        _checkpoint(kernel, "edit:committed")
        duration_ms = (time.perf_counter() - started) * 1000.0
        extra = {**kernel.hooks.attribution("edit", slot), "timeout_s": timeout_s, "no_op": True}
        if label:
            extra["label"] = label
        kernel.hooks.emit_event(
            kernel.events,
            op_kind="edit",
            slot=slot,
            key=key,
            status="ok",
            duration_ms=duration_ms,
            extra=extra,
        )
        return parent_snap, receipt
    if getattr(kernel, "scope", None) is not None:
        from corsi.substrate.storage.snapshot_store import ScopeViolation

        violations = kernel.scope.violations(cand_result.diff)
        if violations:
            raise ScopeViolation(tuple(v.path for v in violations), violations=violations)
    new_snap = kernel.snapshots.save(cand_result.snapshot)
    _commit_slot_state_if_present(kernel, slot, key, receipt, role="optimize")
    bind_snapshot = getattr(kernel, "_bind_candidate_model_snapshot", None)
    if getattr(kernel, "trainer", None) is not None and callable(bind_snapshot):
        bind_snapshot(key, new_snap)
    diff = kernel.run_state.diff(new_snap.snapshot_id, against=origin_parent_id or base_snapshot)
    kernel.run_state.record_scratch(
        key,
        new_snap.snapshot_id,
        base_snapshot_id=base_snapshot,
        origin_parent_id=origin_parent_id or base_snapshot,
        step_key=key,
        focus_paths=tuple(getattr(request, "focus_paths", ()) or ()),
        intent=str(getattr(request, "instruction", "") or ""),
        diff_fingerprint=diff.fingerprint,
        diff_stat=diff.stat,
    )
    _checkpoint(kernel, f"{slot}:result")
    if slot.endswith(".optimize"):
        _checkpoint(kernel, "optimize:result")
    _store_cached(kernel, cache_key, (new_snap.snapshot_id, receipt))
    _checkpoint(kernel, f"{slot}:saved")
    _checkpoint(kernel, "call:completed")
    _save_call_terminal(
        kernel,
        key,
        "completed",
        value=encode({"snapshot_id": new_snap.snapshot_id}),
        stage=slot,
        op_kind="edit",
        snapshot_id=new_snap.snapshot_id,
    )
    _checkpoint(kernel, f"{slot}:committed")
    _checkpoint(kernel, "call:committed")
    _checkpoint(kernel, "edit:committed")
    duration_ms = (time.perf_counter() - started) * 1000.0
    extra = {**kernel.hooks.attribution("edit", slot), "timeout_s": timeout_s}
    if label:
        extra["label"] = label
    kernel.hooks.emit_event(
        kernel.events,
        op_kind="edit",
        slot=slot,
        key=key,
        status="ok",
        duration_ms=duration_ms,
        extra=extra,
    )
    return new_snap, receipt


def run_edit(
    kernel: Any,
    key: str,
    base_snapshot: str,
    editor: Any,
    *,
    request: Any,
    origin_parent_id: str | None = None,
    scope_override: ScopeSpec | None = None,
    slot: str = "optimize",
    label: str | None = None,
    config_override: Mapping[str, Any] | None = None,
) -> tuple[Snapshot, Any]:
    return _drive_sync_steps(
        kernel,
        run_edit_steps(
            kernel,
            key,
            base_snapshot,
            editor,
            request=request,
            origin_parent_id=origin_parent_id,
            scope_override=scope_override,
            slot=slot,
            label=label,
            config_override=config_override,
        ),
    )


def run_edit_steps(
    kernel: Any,
    key: str,
    base_snapshot: str,
    editor: Any,
    *,
    request: Any,
    origin_parent_id: str | None = None,
    scope_override: ScopeSpec | None = None,
    slot: str = "optimize",
    label: str | None = None,
    config_override: Mapping[str, Any] | None = None,
):
    from corsi.substrate.storage.snapshot_store import ScopeViolation

    cache_key = _validate_call_key(key)
    _replay_terminal_failure(kernel, key)
    hit, cached = _load_cached(kernel, cache_key)
    if hit:
        snap_id, receipt = cached
        _save_call_terminal(
            kernel,
            key,
            "completed",
            value=encode({"snapshot_id": snap_id}),
            stage=slot,
            op_kind="edit",
            snapshot_id=snap_id if snap_id != base_snapshot else None,
        )
        _record_reused_event(kernel, key)
        return kernel.snapshots.load(snap_id), receipt
    _check_not_cancelled(kernel)
    started = time.perf_counter()
    raw_artifacts = _extract_artifact_refs(request)
    cleanup_callbacks: list[Any] = []
    should_cleanup = False
    try:
        prep = _prepare_edit(
            kernel,
            key,
            base_snapshot,
            editor,
            request=request,
            scope_override=scope_override,
            slot=slot,
            config_override=config_override,
        )
        editor = prep.editor
        spec_input = prep.spec_input
        parent_snap = prep.parent_snap
        effective_scope = prep.effective_scope
        resolved_request = prep.request
        ctx = prep.ctx
        policy = prep.policy
        validator = prep.validator
        validate_fn = prep.validate_fn
        timeout_s = prep.timeout_s
        artifact_collector = prep.artifact_collector
        if not in_parallel_batch():
            kernel.active_stage = slot.rsplit(".", 1)[-1]
        _record_call_identity(
            kernel,
            key,
            stage=slot,
            role="edit",
            request=request,
            slot=slot,
            spec_fallback=spec_input,
            base_snapshot=base_snapshot,
            ctx=ctx,
            raw_artifacts=raw_artifacts,
        )
        if getattr(editor, "execution_mode", "subprocess") == "subprocess":
            spec = spec_input if spec_input is not None else _derive_operator_spec(editor, kernel, slot)
            if spec is None:
                raise TypeError(
                    f"Subprocess editor {type(editor).__name__} must be importable with serializable config"
                )
            cand_result, receipt = yield from execute_edit_subprocess_steps(
                kernel,
                key,
                spec,
                parent_snap=parent_snap,
                effective_scope=effective_scope,
                workspace_policy=policy,
                request=resolved_request,
                ctx=ctx,
                slot=slot,
                timeout_s=timeout_s,
                validate_fn=validate_fn,
                cleanup_out=cleanup_callbacks,
            )
        else:
            if spec_input is not None:
                cand_result, receipt = _wrap_in_process_error(
                    _edit_in_process,
                    kernel,
                    editor,
                    parent_snap,
                    effective_scope,
                    policy,
                    validator,
                    validate_fn,
                    resolved_request,
                    ctx,
                )
            else:
                cand_result, receipt = _edit_in_process(
                    kernel,
                    editor,
                    parent_snap,
                    effective_scope,
                    policy,
                    validator,
                    validate_fn,
                    resolved_request,
                    ctx,
                )
            flush_in_process_artifacts(kernel, key, artifact_collector)
        finalized = _finalize_edit(
            kernel,
            key,
            cache_key,
            parent_snap,
            cand_result,
            receipt,
            base_snapshot=base_snapshot,
            origin_parent_id=origin_parent_id,
            request=resolved_request,
            slot=slot,
            timeout_s=timeout_s,
            started=started,
            label=label,
        )
        should_cleanup = True
        return finalized
    except (*_DETERMINISTIC_CALL_ERRORS, ScopeViolation) as exc:
        _record_failure_terminal(kernel, key, exc, stage=slot, op_kind="edit")
        should_cleanup = True
        raise
    except BudgetExhausted:
        should_cleanup = True
        raise
    finally:
        if should_cleanup:
            for cleanup_fn in cleanup_callbacks:
                with contextlib.suppress(Exception):
                    cleanup_fn()
