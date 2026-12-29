# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Filter sequence orchestration helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from corsi.contracts.models import Decision
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.capabilities import deterministic_rng
from corsi.orchestration.engine.call_records import (
    _check_not_cancelled,
    _extract_artifact_refs,
    _load_cached,
    _record_call_identity,
    _store_cached,
    _validate_call_key,
)
from corsi.orchestration.engine.compute import _execute_read_operator_steps
from corsi.orchestration.engine.subprocess_common import _drive_sync_steps


def _prepare_filter_item(
    spec_list: Sequence[Any],
    idx: int,
    flt: Any,
) -> tuple[Any, Any, str, Mapping[str, Any] | None]:
    item_cfg: Mapping[str, Any] | None = None
    if idx < len(spec_list) and isinstance(spec_list[idx], Mapping):
        raw_cfg = spec_list[idx].get("config")
        if isinstance(raw_cfg, Mapping):
            item_cfg = raw_cfg
    flt_input: Any = flt
    if isinstance(flt, Mapping):
        from corsi.kernel.evaluation.managed import construct

        if item_cfg is None and isinstance(flt.get("config"), Mapping):
            item_cfg = flt.get("config")
        flt = construct(dict(flt))
    elif idx < len(spec_list) and isinstance(spec_list[idx], Mapping):
        spec_item = spec_list[idx]
        cls = type(flt)
        matches_cls = spec_item.get("module") == cls.__module__ and spec_item.get("name") == cls.__qualname__
        if matches_cls and getattr(cls, "execution_mode", "in_process") == "subprocess":
            flt_input = dict(spec_item)
    flt_slot = getattr(flt, "slot", None) or f"filter_{idx}:{type(flt).__name__}"
    return flt, flt_input, flt_slot, item_cfg


def _filter_step_config_override(
    kernel: Any,
    key: str,
    item_cfg: Mapping[str, Any] | None,
    config_override: Mapping[str, Any] | None,
) -> Mapping[str, Any] | None:
    has_override_seed = bool(config_override) and "seed" in config_override
    has_item_seed = bool(item_cfg) and "seed" in item_cfg
    if has_override_seed or has_item_seed:
        return config_override
    merged = dict(config_override) if config_override else {}
    run_seed = int((getattr(kernel, "config", None) or {}).get("run_seed", 0))
    merged["seed"] = deterministic_rng(run_seed, key).randrange(0, 2**31)
    return merged


def _run_filter_sequence(
    kernel: Any,
    key: str,
    filters: Sequence[Any],
    *,
    request: Any,
    target_snapshot_id: str | None = None,
    slot: str | None = None,
    config_override: Mapping[str, Any] | None = None,
) -> Decision:
    return _drive_sync_steps(
        kernel,
        _run_filter_sequence_steps(
            kernel,
            key,
            filters,
            request=request,
            target_snapshot_id=target_snapshot_id,
            slot=slot,
            config_override=config_override,
        ),
    )


def _run_filter_sequence_steps(
    kernel: Any,
    key: str,
    filters: Sequence[Any],
    *,
    request: Any,
    target_snapshot_id: str | None = None,
    slot: str | None = None,
    config_override: Mapping[str, Any] | None = None,
):
    if not filters:
        return Decision(True, "No filter operators configured")
    _record_call_identity(
        kernel,
        key,
        stage="filter",
        role="filter",
        request=request,
        slot=slot or "filter",
        raw_artifacts=_extract_artifact_refs(request),
    )
    raw_filter_specs = (getattr(kernel, "operators", None) or {}).get(slot or "filter")
    spec_list = (
        raw_filter_specs
        if isinstance(raw_filter_specs, Sequence) and not isinstance(raw_filter_specs, (str, bytes))
        else []
    )
    last_decision = Decision(True, "Passed all filters")
    for idx, raw_flt in enumerate(filters):
        step_key = f"{key}:{idx}"
        step_cache = _validate_call_key(step_key)
        hit, cached = _load_cached(kernel, step_cache)
        if hit:
            if not isinstance(cached, Decision):
                raise InvalidOperatorOutput(f"Cached filter output for {step_key} must be Decision")
            last_decision = cached
            if not cached.accepted or cached.action == "abort_proposal":
                return cached
            continue
        _check_not_cancelled(kernel)
        flt, flt_input, flt_slot, item_cfg = _prepare_filter_item(spec_list, idx, raw_flt)
        eff_override = _filter_step_config_override(kernel, key, item_cfg, config_override)
        decision, _eff_role, _eff_slot, _timeout_s = yield from _execute_read_operator_steps(
            kernel,
            step_key,
            flt_input,
            request=request,
            role="filter",
            slot=flt_slot,
            config=item_cfg,
            config_override=eff_override,
            snapshot_id=target_snapshot_id,
        )
        if not isinstance(decision, Decision):
            raise InvalidOperatorOutput(f"Filter operator {type(flt).__name__} must return Decision")
        _store_cached(kernel, step_cache, decision)
        last_decision = decision
        if not decision.accepted or decision.action == "abort_proposal":
            return decision
    return last_decision
