# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ReadOperator preparation, execution, and run_compute helpers."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, is_dataclass, replace
from typing import Any

from corsi.contracts.interfaces import InvalidInsightError, StatePermissionError
from corsi.contracts.models import (
    Decision,
    DecisionSummary,
    DiagnoseInput,
    FilterInput,
    GateInput,
    RolloutInput,
    RolloutPlan,
    SelectInput,
    TrainTask,
)
from corsi.contracts.validation import (
    InvalidEvaluationResult,
    InvalidOperatorOutput,
    OperatorConfigurationError,
)
from corsi.kernel.dispatch.worker import ExecutionFailed, encode
from corsi.orchestration.capabilities import (
    _build_operator_context,
    _commit_slot_state_if_present,
    _derive_operator_spec,
    _extract_insights,
    build_comparison_inputs,
    flush_in_process_artifacts,
    in_parallel_batch,
    infer_role,
    resolve_artifact_value,
    verify_benchmark_tool_artifacts,
)
from corsi.orchestration.engine.call_records import (
    _DETERMINISTIC_CALL_ERRORS,
    _check_not_cancelled,
    _checkpoint,
    _extract_artifact_refs,
    _invoke_read_operator,
    _load_cached,
    _record_call_identity,
    _record_failure_terminal,
    _record_reused_event,
    _replay_terminal_failure,
    _save_call_terminal,
    _store_cached,
    _validate_call_key,
)
from corsi.orchestration.engine.subprocess_common import _drive_sync_steps, _validate_resource_request
from corsi.orchestration.engine.subprocess_read import execute_read_subprocess_steps
from corsi.substrate.leasing.probe_spi import ResourceRequest
from corsi.substrate.metering.llm_meter import BudgetExhausted


@dataclass(frozen=True)
class _ReadCallEnrichment:
    request: Any


@dataclass(frozen=True)
class _PreparedReadOp:
    operator: Any
    spec_input: dict[str, Any] | None
    eff_role: str
    eff_slot: str
    timeout_s: float
    ctx: Any
    request: Any
    artifact_collector: list[dict[str, str]]
    exec_mode: str
    resource_request: ResourceRequest | None = None


def _enrich_read_call(
    kernel: Any,
    key: str,
    operator: Any,
    request: Any,
    *,
    role: str,
    slot: str,
    snapshot_id: str | None,
) -> _ReadCallEnrichment:
    """Enrich typed request envelopes from kernel state and resolve ArtifactRefs."""
    op_cls = operator if isinstance(operator, type) else type(operator)
    request = resolve_artifact_value(kernel, key, request, name="request")

    if role == "rollout" and isinstance(request, RolloutInput):
        tasks = request.tasks
        cached = request.cached_results
        if tasks is None and hasattr(kernel, "tasks"):
            tasks = tuple(
                TrainTask(t.task_id, json.dumps(t.public_input))
                for t in kernel.tasks
                if getattr(t, "split", "train") == "train"
            )
        if cached is None and callable(getattr(kernel, "cached_rollouts", None)):
            archive = getattr(kernel, "archive", None)
            if archive is not None:
                from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder

                loaded = EvaluationRecorder(archive).load("baseline")
                if loaded:
                    cached = kernel.cached_rollouts(request.parent_id, loaded[-1]["report"])
        if tasks != request.tasks or cached != request.cached_results:
            request = replace(request, tasks=tasks, cached_results=cached)

    elif role == "filter" and isinstance(request, FilterInput):
        cand_id = getattr(request.candidate, "snapshot_id", snapshot_id)
        parent_id = getattr(request.parent, "snapshot_id", None)
        if getattr(op_cls, "comparison_inputs", False) and cand_id:
            cmp_data = build_comparison_inputs(
                kernel,
                slot,
                role,
                candidate_id=cand_id,
                parent_id=parent_id,
                comparison_snapshot_ids=request.comparison_snapshot_ids,
                screened_siblings=request.screened_siblings,
                comparison_paths=request.comparison_paths,
            )
            cmp_updates: dict[str, Any] = {}
            if "candidate_values" in cmp_data and request.candidate_values is None:
                cmp_updates["candidate_values"] = cmp_data["candidate_values"]
            if (
                "reference_values" in cmp_data
                and not request.reference_values
                and request.candidate_values is None
            ):
                cmp_updates["reference_values"] = tuple(cmp_data["reference_values"])
            if cmp_updates:
                request = replace(request, **cmp_updates)
        tool_artifacts = request.tool_artifacts or ()
        if tool_artifacts and not request.benchmark_tool_receipts:
            receipts = tuple(verify_benchmark_tool_artifacts(kernel, tool_artifacts))
            request = replace(request, benchmark_tool_receipts=receipts)

    elif role == "gate" and isinstance(request, GateInput):
        cand_val = request.candidate_val
        parent_val = request.parent_val
        cand_has_items = isinstance(cand_val, Mapping) and "items" in cand_val
        parent_has_items = isinstance(parent_val, Mapping) and "items" in parent_val
        if cand_has_items or parent_has_items:
            from corsi.contracts.evaluation import validate_comparable
            from corsi.contracts.validation import validate_train_feedback
            from corsi.kernel.evaluation.evaluator import operator_feedback, validation_feedback

            cand_split = cand_val.get("split") if cand_has_items else None
            parent_split = parent_val.get("split") if parent_has_items else None
            is_train_gate = bool(request.full_feedback) and cand_split != "val" and parent_split != "val"

            def _sanitize_gate_side(val: Any) -> Any:
                if not (isinstance(val, Mapping) and "items" in val):
                    return val
                if is_train_gate:
                    if val.get("conditions") is None:
                        raise InvalidEvaluationResult("Train Gate requires conditions")
                    try:
                        validate_train_feedback(
                            val, parent_id=val.get("snapshot_id"), conditions=val["conditions"]
                        )
                    except (ValueError, KeyError, TypeError) as exc:
                        raise InvalidEvaluationResult(str(exc)) from exc
                    if val.get("complete") is not True:
                        raise InvalidEvaluationResult("Train Gate requires complete comparable feedback")
                    return operator_feedback(val)
                if val.get("split") != "val" or val.get("complete") is not True:
                    raise InvalidEvaluationResult("Gate requires complete validation reports")
                if "conditions" in val:
                    try:
                        return validation_feedback(val)
                    except (ValueError, KeyError, TypeError) as exc:
                        raise InvalidEvaluationResult(str(exc)) from exc
                return operator_feedback(val)

            if cand_has_items and parent_has_items:
                if is_train_gate:
                    cond_p = parent_val.get("conditions")
                    cond_c = cand_val.get("conditions")
                    if cond_p is None or cond_c is None or cond_p != cond_c:
                        raise InvalidEvaluationResult("Train Gate requires comparable conditions")
                elif "run_id" in cand_val and "run_id" in parent_val:
                    try:
                        validate_comparable(dict(cand_val), dict(parent_val))
                    except (ValueError, KeyError, TypeError) as exc:
                        raise InvalidEvaluationResult(str(exc)) from exc
                elif "conditions" in cand_val or "conditions" in parent_val:
                    if cand_val.get("conditions") != parent_val.get("conditions"):
                        raise InvalidEvaluationResult("Incomparable conditions")

            cand_sanitized = _sanitize_gate_side(cand_val)
            parent_sanitized = _sanitize_gate_side(parent_val)
            request = replace(request, candidate_val=cand_sanitized, parent_val=parent_sanitized)
            cand_val, parent_val = cand_sanitized, parent_sanitized
        paired_cfg = (getattr(kernel, "config", None) or {}).get("pairwise")
        if (
            paired_cfg is not None
            and request.pairwise_report is None
            and callable(getattr(kernel, "pairwise", None))
        ):
            cand_id = cand_val.snapshot_id if hasattr(cand_val, "snapshot_id") else cand_val.get("snapshot_id")
            parent_id = (
                parent_val.snapshot_id if hasattr(parent_val, "snapshot_id") else parent_val.get("snapshot_id")
            )
            attempt_key = key.split(":", 1)[0]
            if cand_id and parent_id:
                pair_report = kernel.pairwise(
                    attempt_key,
                    parent_id,
                    cand_id,
                    gates={"candidate_gate": cand_val, "parent_gate": parent_val},
                )
                request = replace(request, pairwise_report=pair_report)

    return _ReadCallEnrichment(
        request=request,
    )


def _validate_read_result(result: Any, request: Any, *, role: str) -> Any:
    """Validate structured results produced by standard 5 readonly operator roles."""
    from corsi.contracts.models import (
        DiagnosisReport,
        ParentSelection,
        Selection,
    )
    from corsi.contracts.validation import (
        validate_decision,
        validate_diagnosis,
        validate_joint_diagnosis,
        validate_rollout_plan,
        validate_selection,
    )

    if role == "select":
        if isinstance(request, SelectInput):
            if not isinstance(result, (Selection, ParentSelection)):
                raise InvalidOperatorOutput(
                    f"Select operator must return Selection or ParentSelection, got {type(result).__name__}"
                )
            if request.versions is not None:
                return validate_selection(result, request.versions, count=request.parent_count)
        return result
    if role == "rollout":
        if isinstance(request, RolloutInput):
            if not isinstance(result, RolloutPlan):
                raise InvalidOperatorOutput(
                    f"Rollout operator must return RolloutPlan, got {type(result).__name__}"
                )
            train_ids = (
                tuple(t.task_id for t in request.tasks) if request.tasks is not None else tuple(request.task_ids)
            )
            if train_ids:
                return validate_rollout_plan(
                    result,
                    parent_id=request.parent_id,
                    train_task_ids=train_ids,
                    cached_results=request.cached_results or (),
                )
        return result
    if role == "diagnose":
        from corsi.contracts.models import EditTask

        if isinstance(request, DiagnoseInput):
            if not isinstance(result, (DiagnosisReport, EditTask)):
                raise InvalidOperatorOutput(
                    f"Diagnose operator must return DiagnosisReport or EditTask, got {type(result).__name__}"
                )
            if isinstance(result, DiagnosisReport):
                rollout_obj = request.rollout
                report = getattr(rollout_obj, "report", rollout_obj)
                task_ids: tuple[str, ...] = ()
                if isinstance(report, Mapping):
                    task_ids = tuple(t[0] for t in (report.get("conditions") or {}).get("tasks") or ())
                parent_files = tuple(getattr(request.parent, "files", ()))
                if task_ids and parent_files:
                    result = validate_diagnosis(
                        result,
                        parent_id=request.parent.snapshot_id,
                        task_ids=task_ids,
                        paths=parent_files,
                    )
                joint_branches = getattr(request, "joint_branches", ())
                if joint_branches:
                    validate_joint_diagnosis(result, joint_branches)
        return result
    if role in ("filter", "gate"):
        if isinstance(request, (FilterInput, GateInput)) and not isinstance(result, Decision):
            raise InvalidOperatorOutput(
                f"{role.capitalize()} operator must return Decision, got {type(result).__name__}"
            )
        if isinstance(result, Decision):
            return validate_decision(result)
        return result
    return result


def _prepare_read_operator(
    kernel: Any,
    key: str,
    operator: Any,
    request: Any,
    *,
    role: str | None = None,
    slot: str | None = None,
    config: Mapping[str, Any] | None = None,
    config_override: Mapping[str, Any] | None = None,
    snapshot_id: str | None = None,
    resource_request: ResourceRequest | None = None,
) -> _PreparedReadOp:
    spec_input = dict(operator) if isinstance(operator, Mapping) else None
    if spec_input is not None:
        from corsi.kernel.evaluation.managed import construct

        operator = construct(spec_input)
    eff_resource_request = _validate_resource_request(
        resource_request if resource_request is not None else getattr(operator, "resource_request", None)
    )
    eff_role = infer_role(operator, role=role, slot=slot)
    eff_slot = slot or eff_role
    timeout_s = kernel.hooks.resolve_timeout("compute", eff_slot)
    enriched = _enrich_read_call(
        kernel,
        key,
        operator,
        request,
        role=eff_role,
        slot=eff_slot,
        snapshot_id=snapshot_id,
    )
    request = enriched.request
    exec_mode = getattr(operator, "execution_mode", "subprocess" if spec_input is not None else "in_process")
    include_caps = exec_mode != "subprocess"
    artifact_collector: list[dict[str, str]] = []
    ctx = _build_operator_context(
        kernel,
        key,
        role=eff_role,
        slot=eff_slot,
        config=config,
        config_override=config_override,
        snapshot_id=snapshot_id,
        include_capabilities=include_caps,
        artifact_collector=artifact_collector,
        operator=operator,
    )
    return _PreparedReadOp(
        operator=operator,
        spec_input=spec_input,
        eff_role=eff_role,
        eff_slot=eff_slot,
        timeout_s=timeout_s,
        ctx=ctx,
        request=request,
        artifact_collector=artifact_collector,
        exec_mode=exec_mode,
        resource_request=eff_resource_request,
    )


def _finish_read_operator(
    kernel: Any,
    key: str,
    operator: Any,
    result: Any,
    request: Any,
    *,
    eff_role: str,
    eff_slot: str,
    timeout_s: float,
    snapshot_id: str | None = None,
) -> tuple[Any, str, str, float]:
    result = _validate_read_result(result, request, role=eff_role)
    emitted = _extract_insights(result)
    if emitted:
        allowed = bool(getattr(operator, "writes_insights", False))
        kernel.run_state.append_insights(key, emitted, writer_allowed=allowed)
    _commit_slot_state_if_present(kernel, eff_slot, key, result, role=eff_role)
    if snapshot_id and isinstance(result, Decision) and kernel.run_state.has_record(snapshot_id):
        summary = DecisionSummary(
            slot=eff_slot,
            accepted=result.accepted,
            action=result.action or ("accept" if result.accepted else "reject"),
            reason=result.reason,
        )
        if eff_role == "filter":
            kernel.run_state.attach_filter_decision(key, snapshot_id, summary)
        elif eff_role == "gate":
            kernel.run_state.attach_gate_decision(key, snapshot_id, summary)
    return result, eff_role, eff_slot, timeout_s


def _wrap_in_process_error(fn, *args, **kwargs):
    from corsi.substrate.storage.snapshot_store import ScopeViolation

    passthrough = (
        BudgetExhausted,
        InterruptedError,
        ExecutionFailed,
        InvalidOperatorOutput,
        InvalidEvaluationResult,
        InvalidInsightError,
        ScopeViolation,
        StatePermissionError,
        TimeoutError,
        OperatorConfigurationError,
    )
    try:
        return fn(*args, **kwargs)
    except passthrough:
        raise
    except Exception as exc:
        raise ExecutionFailed({"status": "failed", "reason": f"{type(exc).__name__}: {exc}"}) from exc




def _subprocess_read_params(
    operator: Any,
    spec_input: dict[str, Any] | None,
    kernel: Any,
    eff_slot: str,
) -> tuple[dict[str, Any], str]:
    from corsi.contracts.interfaces import resolve_operator_method

    spec = spec_input if spec_input is not None else _derive_operator_spec(operator, kernel, eff_slot)
    if spec is None:
        raise TypeError(
            f"Subprocess operator {type(operator).__name__} must be importable with serializable config"
        )
    method = "run" if resolve_operator_method(operator, "run") is not None else "__call__"
    return spec, method


def _prepare_and_record_read(
    kernel: Any,
    key: str,
    operator: Any,
    *,
    request: Any,
    role: str | None = None,
    slot: str | None = None,
    config: Mapping[str, Any] | None = None,
    config_override: Mapping[str, Any] | None = None,
    snapshot_id: str | None = None,
    resource_request: ResourceRequest | None = None,
) -> _PreparedReadOp:
    original_request = request
    raw_artifacts = _extract_artifact_refs(original_request)
    prepared = _prepare_read_operator(
        kernel,
        key,
        operator,
        request,
        role=role,
        slot=slot,
        config=config,
        config_override=config_override,
        snapshot_id=snapshot_id,
        resource_request=resource_request,
    )
    if not in_parallel_batch():
        eff_stage = prepared.eff_role or prepared.eff_slot
        if eff_stage in ("select", "rollout", "diagnose", "optimize", "filter", "gate"):
            kernel.active_stage = eff_stage
        elif getattr(kernel, "active_stage", None) not in (
            "select",
            "rollout",
            "diagnose",
            "optimize",
            "filter",
            "gate",
        ):
            kernel.active_stage = "diagnose"
    id_request = original_request
    pairwise_val = getattr(prepared.request, "pairwise_report", None)
    if pairwise_val is not None and is_dataclass(original_request) and hasattr(original_request, "pairwise_report"):
        id_request = replace(original_request, pairwise_report=pairwise_val)
    _record_call_identity(
        kernel,
        key,
        stage=prepared.eff_role or prepared.eff_slot,
        role=prepared.eff_role,
        request=id_request,
        slot=prepared.eff_slot,
        spec_fallback=prepared.spec_input,
        sanitized_request=prepared.request,
        ctx=prepared.ctx,
        raw_artifacts=raw_artifacts,
    )
    return prepared


def _execute_read_operator(
    kernel: Any,
    key: str,
    operator: Any,
    *,
    request: Any,
    role: str | None = None,
    slot: str | None = None,
    config: Mapping[str, Any] | None = None,
    config_override: Mapping[str, Any] | None = None,
    snapshot_id: str | None = None,
    resource_request: ResourceRequest | None = None,
) -> tuple[Any, str, str, float]:
    return _drive_sync_steps(
        kernel,
        _execute_read_operator_steps(
            kernel,
            key,
            operator,
            request=request,
            role=role,
            slot=slot,
            config=config,
            config_override=config_override,
            snapshot_id=snapshot_id,
            resource_request=resource_request,
        ),
    )


def _execute_read_operator_steps(
    kernel: Any,
    key: str,
    operator: Any,
    *,
    request: Any,
    role: str | None = None,
    slot: str | None = None,
    config: Mapping[str, Any] | None = None,
    config_override: Mapping[str, Any] | None = None,
    snapshot_id: str | None = None,
    resource_request: ResourceRequest | None = None,
):
    prep = _prepare_and_record_read(
        kernel,
        key,
        operator,
        request=request,
        role=role,
        slot=slot,
        config=config,
        config_override=config_override,
        snapshot_id=snapshot_id,
        resource_request=resource_request,
    )
    if prep.exec_mode == "subprocess":
        spec, method = _subprocess_read_params(prep.operator, prep.spec_input, kernel, prep.eff_slot)
        result = yield from execute_read_subprocess_steps(
            kernel,
            key,
            spec,
            method=method,
            request=prep.request,
            ctx=prep.ctx,
            role=prep.eff_role,
            slot=prep.eff_slot,
            timeout_s=prep.timeout_s,
            snapshot_id=snapshot_id,
            resource_request=prep.resource_request,
        )
    else:
        if prep.spec_input is not None:
            result = _wrap_in_process_error(_invoke_read_operator, prep.operator, prep.request, prep.ctx)
        else:
            result = _invoke_read_operator(prep.operator, prep.request, prep.ctx)
        flush_in_process_artifacts(kernel, key, prep.artifact_collector)
    return _finish_read_operator(
        kernel,
        key,
        prep.operator,
        result,
        prep.request,
        eff_role=prep.eff_role,
        eff_slot=prep.eff_slot,
        timeout_s=prep.timeout_s,
        snapshot_id=snapshot_id,
    )


def _finalize_compute(
    kernel: Any,
    key: str,
    cache_key: str,
    result: Any,
    *,
    eff_slot: str,
    timeout_s: float,
    started: float,
    label: str | None,
    eff_role: str | None = None,
) -> Any:
    _checkpoint(kernel, f"{eff_role or eff_slot}:result")
    _store_cached(kernel, cache_key, result)
    _checkpoint(kernel, f"{eff_role or eff_slot}:saved")
    _checkpoint(kernel, "call:completed")
    _save_call_terminal(
        kernel,
        key,
        "completed",
        value=encode(result),
        stage=eff_role or eff_slot,
        op_kind="compute",
    )
    _checkpoint(kernel, f"{eff_role or eff_slot}:committed")
    _checkpoint(kernel, "call:committed")
    _checkpoint(kernel, "compute:committed")
    duration_ms = (time.perf_counter() - started) * 1000.0
    extra = {**kernel.hooks.attribution("compute", eff_slot), "timeout_s": timeout_s}
    if label:
        extra["label"] = label
    kernel.hooks.emit_event(
        kernel.events,
        op_kind="compute",
        slot=eff_slot,
        key=key,
        status="ok",
        duration_ms=duration_ms,
        extra=extra,
    )
    return result


def run_compute(
    kernel: Any,
    key: str,
    operator: Any,
    *,
    request: Any,
    target_snapshot_id: str | None = None,
    slot: str | None = None,
    role: str | None = None,
    label: str | None = None,
    config_override: Mapping[str, Any] | None = None,
    resource_request: ResourceRequest | None = None,
) -> Any:
    """Execute a ReadOperator; ``resource_request`` is validated and enforced on subprocess runs."""
    return _drive_sync_steps(
        kernel,
        run_compute_steps(
            kernel,
            key,
            operator,
            request=request,
            target_snapshot_id=target_snapshot_id,
            slot=slot,
            role=role,
            label=label,
            config_override=config_override,
            resource_request=resource_request,
        ),
    )


def run_compute_steps(
    kernel: Any,
    key: str,
    operator: Any,
    *,
    request: Any,
    target_snapshot_id: str | None = None,
    slot: str | None = None,
    role: str | None = None,
    label: str | None = None,
    config_override: Mapping[str, Any] | None = None,
    resource_request: ResourceRequest | None = None,
):
    from corsi.substrate.storage.snapshot_store import ScopeViolation

    if operator is None:
        raise OperatorConfigurationError(f"Operator for slot {slot!r} is not configured")
    _validate_resource_request(resource_request)
    cache_key = _validate_call_key(key)
    is_filter_seq = isinstance(operator, Sequence) and not isinstance(operator, (str, bytes))
    eff_stage = "filter" if is_filter_seq else (role or slot)
    _replay_terminal_failure(kernel, key)
    hit, cached = _load_cached(kernel, cache_key)
    if hit:
        _save_call_terminal(kernel, key, "completed", value=encode(cached), stage=eff_stage, op_kind="compute")
        _record_reused_event(kernel, key)
        return cached
    _check_not_cancelled(kernel)
    started = time.perf_counter()
    try:
        if is_filter_seq:
            if resource_request is not None:
                raise ValueError("resource_request is not supported for filter sequences")
            from corsi.orchestration.engine.filters import _run_filter_sequence_steps

            result = yield from _run_filter_sequence_steps(
                kernel,
                key,
                operator,
                request=request,
                target_snapshot_id=target_snapshot_id,
                slot=slot,
                config_override=config_override,
            )
            eff_role = "filter"
            eff_slot = slot or "filter"
            timeout_s = kernel.hooks.resolve_timeout("compute", eff_slot)
        else:
            result, eff_role, eff_slot, timeout_s = yield from _execute_read_operator_steps(
                kernel,
                key,
                operator,
                request=request,
                role=role,
                slot=slot,
                config_override=config_override,
                snapshot_id=target_snapshot_id,
                resource_request=resource_request,
            )
    except (*_DETERMINISTIC_CALL_ERRORS, ScopeViolation) as exc:
        _record_failure_terminal(kernel, key, exc, stage=eff_stage, op_kind="compute")
        raise
    return _finalize_compute(
        kernel,
        key,
        cache_key,
        result,
        eff_slot=eff_slot,
        timeout_s=timeout_s,
        started=started,
        label=label,
        eff_role=eff_role,
    )
