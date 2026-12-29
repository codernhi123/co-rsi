# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Durable call record, caching, identity, and invocation helpers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import fields as dataclass_fields
from dataclasses import is_dataclass
from typing import Any

from corsi.contracts.interfaces import InvalidInsightError, StatePermissionError
from corsi.contracts.models import ArtifactRef, DiagnoseInput, FilterInput, GateInput, RolloutInput, SelectInput
from corsi.contracts.validation import InvalidEvaluationResult, InvalidOperatorOutput
from corsi.kernel.dispatch.worker import ExecutionFailed, decode, encode
from corsi.orchestration.engine.subprocess_common import _wire_context
from corsi.substrate.metering.llm_meter import BudgetExhausted


def _check_not_cancelled(kernel: Any) -> None:
    stop_fn = getattr(kernel, "stop_reason", None)
    if callable(stop_fn):
        stop = stop_fn()
        if stop:
            raise BudgetExhausted(str(stop))
    else:
        internal_stop = getattr(kernel, "_stop", None)
        if callable(internal_stop):
            stop = internal_stop()
            if stop:
                raise BudgetExhausted(str(stop))
    cancelled = getattr(kernel, "cancelled", None)
    if callable(cancelled) and cancelled():
        raise BudgetExhausted("cancelled")
    coordinator = getattr(kernel, "coordinator", None)
    if coordinator is not None:
        coord_cancel = getattr(coordinator, "cancellation_requested", None)
        if callable(coord_cancel) and coord_cancel():
            raise BudgetExhausted("cancelled")


def _invoke_read_operator(operator: object, request: object, ctx: Any) -> Any:
    from corsi.contracts.interfaces import resolve_operator_method

    method = resolve_operator_method(operator, "run")
    if method is not None:
        return method(request, ctx)
    if callable(operator):
        return operator(request, ctx)
    raise TypeError(f"Operator {type(operator).__name__} is not callable and has no run()")


def _invoke_edit_operator(editor: object, workspace: Any, request: object, ctx: Any) -> Any:
    from corsi.contracts.interfaces import resolve_operator_method

    method = resolve_operator_method(editor, "edit")
    if method is not None:
        return method(workspace, request, ctx)
    raise TypeError(f"Editor {type(editor).__name__} has no callable edit() or optimize()")


def _validate_call_key(key: str) -> str:
    if not isinstance(key, str) or not key or key.startswith("runtime:"):
        raise ValueError("Expected a nonempty logical submission key")
    return key


def _load_cached(kernel: Any, cache_key: str) -> tuple[bool, Any]:
    saved = kernel.journal.get(cache_key)
    if saved is None:
        return False, None
    return True, decode(saved.get("value"))


_DETERMINISTIC_CALL_ERRORS = (
    InvalidOperatorOutput,
    InvalidEvaluationResult,
    InvalidInsightError,
    ExecutionFailed,
    StatePermissionError,
)


def _checkpoint(kernel: Any, label: str) -> None:
    cb = getattr(kernel, "checkpoint", None)
    if callable(cb):
        cb(label)


def _resolve_call_attempt_id(archive: Any, key: str) -> str | None:
    candidates: list[str] = []
    if ":" in key:
        candidates.append(key.rsplit(":", 1)[0])
    if key.count(":") >= 2:
        candidates.append(key.rsplit(":", 2)[-2])
    if ":" in key:
        candidates.append(key.split(":", 1)[0])
    candidates.append(key)
    for cand in candidates:
        if cand and archive.get(f"{cand}:start") is not None:
            return cand
    return None


def _save_call_terminal(
    kernel: Any,
    key: str,
    status: str,
    *,
    value: Any = None,
    error: dict[str, Any] | None = None,
    stage: str | None = None,
    op_kind: str = "compute",
    snapshot_id: str | None = None,
) -> None:
    stage_val = (stage or op_kind).rsplit(".", 1)[-1]
    if op_kind == "edit" and stage_val == "edit":
        stage_val = "optimize"
    journal = getattr(kernel, "journal", None)
    archive = getattr(kernel, "archive", None)
    if journal is not None and callable(getattr(journal, "get", None)) and callable(getattr(journal, "put", None)):
        term_key = f"call:{key}:terminal"
        if journal.get(term_key) is None:
            payload: dict[str, Any] = {"status": status, "op_kind": op_kind}
            if stage_val:
                payload["stage"] = stage_val
            if value is not None:
                payload["value"] = value
            if error is not None:
                payload["error"] = error
            journal.put(term_key, payload)
    if journal is not None and archive is not None and callable(getattr(journal, "event", None)):
        event_key = f"{key}:call-result"
        attempt_id = _resolve_call_attempt_id(archive, key)
        if attempt_id is not None and archive.get(event_key) is None:
            metadata: dict[str, Any] = {"stage": stage_val or op_kind, "op_kind": op_kind}
            if snapshot_id is not None:
                metadata["snapshot_id"] = snapshot_id
            term_rec = archive.get(f"runtime:call:{key}:terminal")
            term_artifacts = list((term_rec.get("event") or {}).get("artifacts") or ()) if term_rec else []
            op_artifacts: list[dict[str, Any]] = []
            seen_paths = {a.get("path") for a in term_artifacts if isinstance(a, Mapping)}
            ordinal = 0
            while True:
                found = archive.get(f"{key}:artifacts:{ordinal}")
                if found is None:
                    break
                for ref in (found.get("event") or {}).get("artifacts") or ():
                    path = ref.get("path") if isinstance(ref, Mapping) else None
                    if path not in seen_paths:
                        op_artifacts.append(ref)
                        seen_paths.add(path)
                ordinal += 1
            event_kwargs: dict[str, Any] = {
                "call_id": key,
                "attempt_id": attempt_id,
                "status": status,
                "artifacts": [*term_artifacts, *op_artifacts],
                "metadata": metadata,
            }
            if status == "failed":
                err_dict = error or {}
                category = err_dict.get("category")
                event_kwargs["failure_kind"] = "infrastructure" if category == "ExecutionFailed" else "operator"
                event_kwargs["reason"] = str(err_dict.get("reason") or "call failed")
            journal.event(event_key, "call_result", **event_kwargs)


def _record_failure_terminal(
    kernel: Any,
    key: str,
    exc: BaseException,
    *,
    stage: str | None,
    op_kind: str,
) -> None:
    from corsi.substrate.storage.snapshot_store import ScopeViolation

    if not isinstance(exc, (*_DETERMINISTIC_CALL_ERRORS, ScopeViolation)):
        return
    error: dict[str, Any] = {
        "category": type(exc).__name__,
        "reason": str(exc),
    }
    if isinstance(exc, ExecutionFailed):
        error["result"] = encode(exc.result)
    elif isinstance(exc, ScopeViolation):
        error["paths"] = list(getattr(exc, "paths", ()) or ())
        error["unmanaged_paths"] = list(getattr(exc, "unmanaged_paths", ()) or ())
    _save_call_terminal(kernel, key, "failed", error=error, stage=stage, op_kind=op_kind)


def _replay_terminal_failure(kernel: Any, key: str) -> None:
    from corsi.substrate.storage.snapshot_store import ScopeViolation

    journal = getattr(kernel, "journal", None)
    if journal is None or not callable(getattr(journal, "get", None)):
        return
    saved = journal.get(f"call:{key}:terminal")
    if not isinstance(saved, Mapping) or saved.get("status") != "failed":
        return
    err = saved.get("error") if isinstance(saved.get("error"), Mapping) else {}
    category = err.get("category")
    reason = str(err.get("reason") or "call failed")
    if category == "InvalidOperatorOutput":
        raise InvalidOperatorOutput(reason)
    if category == "InvalidEvaluationResult":
        raise InvalidEvaluationResult(reason)
    if category == "InvalidInsightError":
        raise InvalidInsightError(reason)
    if category == "StatePermissionError":
        raise StatePermissionError(reason)
    if category == "ScopeViolation":
        raw_paths = err.get("paths")
        paths = tuple(raw_paths) if isinstance(raw_paths, list) else ((reason,) if reason else ())
        raw_unmanaged = err.get("unmanaged_paths")
        unmanaged = tuple(raw_unmanaged) if isinstance(raw_unmanaged, list) else ()
        raise ScopeViolation(paths, violations=(), unmanaged_paths=unmanaged)
    if category == "ExecutionFailed":
        raw_res = err.get("result")
        res = decode(raw_res) if raw_res is not None else {"status": "failed", "reason": reason}
        raise ExecutionFailed(dict(res) if isinstance(res, Mapping) else {"status": "failed", "reason": reason})


def _store_cached(kernel: Any, cache_key: str, value: Any) -> None:
    kernel.journal.put(cache_key, {"value": encode(value)})


def _extract_metric_value(metrics: Mapping[str, Any] | None, primary_metric: str | None) -> float | None:
    if not isinstance(metrics, Mapping) or not metrics:
        return None
    if primary_metric is not None and primary_metric in metrics:
        raw = metrics.get(primary_metric)
    elif primary_metric is not None:
        return None
    else:
        raw = next(iter(metrics.values()), None)
    if raw is None:
        return None
    return float(raw)


def _try_load_reusable_train_report(archive: Any, eval_id: str, snapshot_id: str) -> Mapping[str, Any] | None:
    if archive is None or not eval_id:
        return None
    from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder

    loaded = EvaluationRecorder(archive).load(eval_id)
    if not loaded or loaded[-1].get("kind") != "report":
        return None
    report = loaded[-1].get("report")
    if not isinstance(report, Mapping):
        return None
    if report.get("complete") is True and report.get("split") == "train" and report.get("snapshot_id") == snapshot_id:
        return report
    return None



def _collect_artifact_refs(value: Any, prefix: str, out: dict[str, Any]) -> None:
    if isinstance(value, ArtifactRef):
        out[prefix] = value
    elif isinstance(value, Mapping):
        for key, item in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            _collect_artifact_refs(item, path, out)
    elif isinstance(value, (tuple, list)):
        for idx, item in enumerate(value):
            _collect_artifact_refs(item, f"{prefix}[{idx}]", out)
    elif is_dataclass(value) and not isinstance(value, type):
        for field_info in dataclass_fields(value):
            if field_info.name in ("parent", "candidate", "rollout"):
                continue
            path = f"{prefix}.{field_info.name}" if prefix else field_info.name
            _collect_artifact_refs(getattr(value, field_info.name), path, out)


def _extract_artifact_refs(mapping: Any) -> dict[str, Any]:
    if not mapping:
        return {}
    out: dict[str, Any] = {}
    if isinstance(mapping, Mapping):
        for key, value in mapping.items():
            _collect_artifact_refs(value, str(key), out)
    else:
        _collect_artifact_refs(mapping, "", out)
    return out


def _lookup_implementation(kernel: Any, slot: str | None) -> dict[str, Any] | None:
    if not slot:
        return None
    operators = getattr(kernel, "operators", None)
    if isinstance(operators, Mapping):
        spec = operators.get(slot)
        if isinstance(spec, Mapping) and "module" in spec and "name" in spec:
            return dict(spec)
    return None


def _build_call_input_payload(
    key: str,
    role: str | None,
    request: Any,
    *,
    base_snapshot: str | None = None,
    sanitized_request: Any = None,
    ctx: Any = None,
    raw_artifacts: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build deterministic canonical input metadata for ``call:{key}:identity``."""
    if base_snapshot is not None:
        payload: dict[str, Any] = {"parent": base_snapshot}
        if request is not None:
            payload["diagnosis"] = request
        if ctx is not None:
            payload["ctx"] = _wire_context(ctx)
        if raw_artifacts:
            payload["artifacts"] = dict(raw_artifacts)
        return payload
    if role == "select" or isinstance(request, SelectInput):
        payload = {
            "versions": tuple(getattr(request, "versions", ()) or ()),
            "history": tuple(getattr(request, "history", ()) or ()),
        }
        if ctx is not None:
            payload["ctx"] = _wire_context(ctx)
        return payload
    if role == "rollout" or isinstance(request, RolloutInput):
        attempt = key[: -len(":rollout")] if key.endswith(":rollout") else None
        parent_id = getattr(request, "parent_id", None)
        payload = {"attempt": attempt, "parent": parent_id}
        tasks = getattr(request, "tasks", None)
        if tasks is None and sanitized_request is not None:
            tasks = getattr(sanitized_request, "tasks", None)
        if tasks is not None:
            payload["tasks"] = tuple(tasks)
        return payload
    if role == "diagnose" or isinstance(request, DiagnoseInput):
        payload = {
            "parent": getattr(getattr(request, "parent", None), "snapshot_id", None),
            "report": getattr(request, "rollout", None),
        }
        if raw_artifacts:
            payload["artifacts"] = dict(raw_artifacts)
        return payload
    if role == "filter" or isinstance(request, FilterInput):
        parent = getattr(request, "parent", None)
        candidate = getattr(request, "candidate", None)
        payload = {
            "parent": getattr(parent, "snapshot_id", None),
            "mutation": {"snapshot_id": getattr(candidate, "snapshot_id", None)},
        }
        for field in (
            "screened_siblings",
            "tool_artifacts",
            "declared_paths",
            "candidate_values",
            "reference_values",
        ):
            val = getattr(request, field, None)
            if (val is None or val == ()) and sanitized_request is not None:
                val = getattr(sanitized_request, field, None)
            if field not in payload and val is not None and val != ():
                payload[field] = (
                    list(val)
                    if field in ("declared_paths", "reference_values") and isinstance(val, tuple)
                    else val
                )
        if raw_artifacts:
            payload["artifacts"] = dict(raw_artifacts)
        return payload
    if role == "gate" or isinstance(request, GateInput):
        cand_val = getattr(request, "candidate_val", None)
        parent_val = getattr(request, "parent_val", None)
        payload = {
            "parent_report": parent_val,
            "child_report": cand_val,
            "full_feedback": bool(getattr(request, "full_feedback", False)),
        }
        pairwise = getattr(request, "pairwise_report", None)
        if pairwise is not None:
            proj = sanitized_request if sanitized_request is not None else request
            payload["pairwise"] = pairwise
            payload["candidate_gate"] = getattr(proj, "candidate_val", cand_val)
            payload["parent_gate"] = getattr(proj, "parent_val", parent_val)
        return payload
    return {"artifacts": dict(raw_artifacts)} if raw_artifacts else {}


def _record_call_identity(
    kernel: Any,
    key: str,
    *,
    stage: str,
    role: str,
    request: Any,
    slot: str | None = None,
    spec_fallback: Mapping[str, Any] | None = None,
    base_snapshot: str | None = None,
    sanitized_request: Any = None,
    ctx: Any = None,
    raw_artifacts: Mapping[str, Any] | None = None,
) -> None:
    journal = getattr(kernel, "journal", None)
    if not key or journal is None or not callable(getattr(journal, "put", None)):
        return
    id_key = f"call:{key}:identity"
    if callable(getattr(journal, "get", None)) and journal.get(id_key) is not None:
        return
    payload = _build_call_input_payload(
        key,
        role,
        request,
        base_snapshot=base_snapshot,
        sanitized_request=sanitized_request,
        ctx=ctx,
        raw_artifacts=raw_artifacts,
    )
    record: dict[str, Any] = {"stage": stage, "role": role, "input": encode(payload)}
    impl = _lookup_implementation(kernel, slot or stage)
    if impl is None and isinstance(spec_fallback, Mapping):
        if "module" in spec_fallback and "name" in spec_fallback:
            impl = dict(spec_fallback)
    if impl is not None:
        record["implementation"] = impl
    round_cfg = getattr(kernel, "round_configuration", None)
    if round_cfg is not None and callable(getattr(round_cfg, "call_identity", None)):
        identity = round_cfg.call_identity(slot) if slot else {}
        if not identity:
            identity = round_cfg.call_identity(role)
        if identity:
            record.update(identity)
    journal.put(id_key, record)


def _record_reused_event(kernel: Any, key: str) -> None:
    journal = getattr(kernel, "journal", None)
    archive = getattr(kernel, "archive", None)
    if not key or journal is None or archive is None:
        return
    if not callable(getattr(journal, "event", None)) or archive.get(f"reused:{key}") is not None:
        return
    source = archive.get(f"runtime:call:{key}:terminal") or archive.get(f"{key}:call-result")
    if source is None:
        return
    attempt_id = _resolve_call_attempt_id(archive, key)
    if attempt_id is None:
        return
    artifacts = list((source.get("event") or {}).get("artifacts") or ())
    journal.event(
        f"reused:{key}",
        "recovery_recorded",
        action="reused",
        call_id=key,
        attempt_id=attempt_id,
        artifacts=artifacts,
    )
