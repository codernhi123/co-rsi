# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Stateless multi-task Validation admission primitives for official, self, and hybrid RSI."""

from __future__ import annotations

import json
import math
from typing import Any

from corsi.contracts.models import Decision


def finite(value: Any) -> bool:
    """Return True iff value is a finite int or float (excluding bool)."""
    try:
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    except OverflowError:
        return False


def _encode_compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))


def _validate_graded_scores(scores: Any, key: tuple[str, int], metrics: tuple[str, ...]) -> None:
    if not isinstance(scores, dict) or any(not finite(scores.get(name)) for name in metrics):
        raise ValueError(f"Missing or invalid decision metric for {key}")
    for name in ("native_pass", "required_pass"):
        if name in metrics and scores.get(name) not in (0, 1):
            raise ValueError("Expected a binary pass flag")
    for name in ("quality_lower_bound", "effective_hybrid_progress", "mechanism_purity"):
        metric_val = scores.get(name)
        if name in metrics and (metric_val is None or not 0 <= metric_val <= 1):
            raise ValueError("Expected a normalized decision metric")
    if "observed_tokens" in scores:
        count = scores.get("observed_tokens")
        if not finite(count) or float(count) < 0:
            raise ValueError("Invalid observed token count")


def _index_validation(items: Any, metrics: tuple[str, ...]) -> dict[tuple[str, int], dict[str, Any]]:
    if not isinstance(items, list) or not items:
        raise ValueError("Nonempty validation items required")
    indexed: dict[tuple[str, int], dict[str, Any]] = {}
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Malformed validation item")
        task_id = item.get("task_id")
        repeat = item.get("repetition", 0)
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("Missing task identity")
        if isinstance(repeat, bool) or not isinstance(repeat, int) or repeat < 0:
            raise ValueError("Invalid repetition")
        key = (task_id, repeat)
        if key in indexed:
            raise ValueError(f"Duplicate validation item: {key}")
        if item.get("status") not in ("graded", "error", "cancelled", "not_started"):
            raise ValueError("Unknown validation item status")
        if item.get("evidence_incomplete"):
            raise ValueError("Incomplete validation evidence")
        if item.get("status") == "graded":
            _validate_graded_scores(item.get("scores"), key, metrics)
        indexed[key] = item
    return indexed


def _check_coverage(report: dict[str, Any], items: dict[tuple[str, int], dict[str, Any]]) -> None:
    """Verify visible task and repetition coverage independently of kernel pre-Gate validation."""
    cond = report.get("conditions") or {}
    for field_name in ("planned", "denominator"):
        if field_name in report and report.get(field_name) != len(items):
            raise ValueError("Validation item count mismatch")
    if "tasks" not in cond and "repetitions" not in cond:
        return
    tasks, count = cond.get("tasks"), cond.get("repetitions")
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise ValueError("Invalid planned repetitions")
    if not isinstance(tasks, (list, tuple)) or len(tasks) * count != len(items):
        raise ValueError("Validation plan coverage mismatch")
    seen: set[str] = set()
    for pair in tasks:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValueError("Invalid planned validation identity")
        key, content = pair
        if not all(isinstance(value, str) and value.strip() for value in pair) or key in seen:
            raise ValueError("Invalid or duplicate validation identity")
        seen.add(key)
        for repeat in range(count):
            item = items.get((key, repeat))
            if item is None or item.get("content_id", content) != content:
                raise ValueError("Missing or mismatched validation item")
            if "snapshot_id" in item and item.get("snapshot_id") != report.get("snapshot_id"):
                raise ValueError("Validation item snapshot mismatch")


def _validate_dataset_inputs(
    candidate_val: Any,
    parent_val: Any,
    *,
    mode: str,
    strict: Any,
    tol: Any,
    quality_weight: Any,
    max_quality_regression: Any,
) -> None:
    if mode not in {"official", "self", "hybrid"}:
        raise ValueError("Invalid dataset policy mode")
    if not isinstance(strict, bool) or not finite(tol) or float(tol) < 0:
        raise ValueError("Invalid strict flag or tolerance")
    bad_q_weight = isinstance(quality_weight, bool) or not finite(quality_weight)
    if bad_q_weight or not 0.0 <= float(quality_weight) < 1.0:
        raise ValueError("quality_weight must be a finite float in [0.0, 1.0)")
    if max_quality_regression is not None:
        bad_q_reg = isinstance(max_quality_regression, bool) or not finite(max_quality_regression)
        if bad_q_reg or float(max_quality_regression) < 0.0:
            raise ValueError("max_quality_regression must be a nonnegative float or None")
    for rep in (candidate_val, parent_val):
        if not isinstance(rep, dict) or rep.get("split") != "val" or rep.get("complete") is not True:
            raise ValueError("Complete formal Validation report required")
        cond = rep.get("conditions")
        if not isinstance(cond, dict) or not cond:
            raise ValueError("Nonempty evaluation conditions required")
    if candidate_val.get("conditions") != parent_val.get("conditions"):
        raise ValueError("Comparison conditions differ")


def _score_mean(
    item_map: dict[tuple[str, int], dict[str, Any]],
    keys: list[tuple[str, int]],
    metric_key: str,
    fallback: float = 0.0,
) -> float:
    total = 0.0
    for key in keys:
        item = item_map.get(key) or {}
        if item.get("status") == "graded":
            val = (item.get("scores") or {}).get(metric_key, fallback)
            total += float(val) if finite(val) else fallback
    return total / float(len(keys))


def _checks_ready(keys: list[tuple[str, int]], *item_maps: dict[tuple[str, int], dict[str, Any]]) -> bool:
    for imap in item_maps:
        for key in keys:
            scores = (imap.get(key) or {}).get("scores") or {}
            for ready_key in ("judgment_ready", "checks.judgment_ready"):
                ready_val = scores.get(ready_key)
                if ready_key in scores and (not finite(ready_val) or float(ready_val) < 1.0 - 1e-9):
                    return False
    return True


def _quality_mean(item_map: dict[tuple[str, int], dict[str, Any]], keys: list[tuple[str, int]]) -> float:
    total = 0.0
    for key in keys:
        scores = (item_map.get(key) or {}).get("scores") or {}
        for q_key in ("hard_progress", "checks.quality_lower_bound", "effective_hybrid_progress"):
            q_val = scores.get(q_key)
            if q_key in scores and finite(q_val):
                total += float(q_val)
                break
    return total / float(len(keys))


def _count_official_regressions(
    c_items: dict[tuple[str, int], dict[str, Any]],
    p_items: dict[tuple[str, int], dict[str, Any]],
    keys: list[tuple[str, int]],
) -> int:
    regressions = 0
    for key in keys:
        p_it = p_items.get(key) or {}
        c_it = c_items.get(key) or {}
        p_ok = p_it.get("status") == "graded"
        c_ok = c_it.get("status") == "graded"
        p_pass = p_ok and float((p_it.get("scores") or {}).get("native_pass", 0.0) or 0.0) >= 1.0 - 1e-9
        c_pass = c_ok and float((c_it.get("scores") or {}).get("native_pass", 0.0) or 0.0) >= 1.0 - 1e-9
        if p_pass and not c_pass:
            regressions += 1
    return regressions


def _decide_self_mode(
    c_items: dict[tuple[str, int], dict[str, Any]],
    p_items: dict[tuple[str, int], dict[str, Any]],
    keys: list[tuple[str, int]],
    *,
    strict: bool,
    tol: float,
) -> Decision:
    if not _checks_ready(keys, c_items, p_items):
        return Decision(False, _encode_compact(dict(mode="self", stage="judgment_incomplete", accepted=False)))
    c_req = _score_mean(c_items, keys, "required_pass", 0.0)
    p_req = _score_mean(p_items, keys, "required_pass", 0.0)
    if abs(c_req - p_req) > tol:
        accepted = c_req > p_req
        return Decision(
            accepted,
            _encode_compact(
                dict(
                    mode="self",
                    stage="self_required_mean",
                    parent=round(p_req, 6),
                    candidate=round(c_req, 6),
                    accepted=accepted,
                )
            ),
        )
    c_qual = _score_mean(c_items, keys, "quality_lower_bound", 0.0)
    p_qual = _score_mean(p_items, keys, "quality_lower_bound", 0.0)
    if abs(c_qual - p_qual) > tol:
        accepted = c_qual > p_qual
        return Decision(
            accepted,
            _encode_compact(
                dict(
                    mode="self",
                    stage="self_quality_mean",
                    parent=round(p_qual, 6),
                    candidate=round(c_qual, 6),
                    accepted=accepted,
                )
            ),
        )
    return Decision(
        not strict,
        _encode_compact(dict(mode="self", stage="tie", quality=round(c_qual, 6), accepted=not strict)),
    )


def admit_dataset(
    candidate_val: dict[str, Any],
    parent_val: dict[str, Any],
    *,
    pairwise: Any = None,
    ctx: Any = None,
    mode: str = "hybrid",
    primary_metric: str = "native_pass",
    max_official_regressions: int | None = None,
    quality_weight: float = 0.0,
    max_quality_regression: float | None = None,
    strict: bool = True,
    tol: float = 1e-6,
) -> Decision:
    """Stateless multi-task Validation admission policy for official, self, and hybrid RSI."""
    _ = (pairwise, ctx)
    _validate_dataset_inputs(
        candidate_val,
        parent_val,
        mode=mode,
        strict=strict,
        tol=tol,
        quality_weight=quality_weight,
        max_quality_regression=max_quality_regression,
    )
    metrics_by_mode = {
        "official": (primary_metric,),
        "self": ("required_pass", "quality_lower_bound"),
        "hybrid": (primary_metric, "native_pass", "effective_hybrid_progress", "mechanism_purity"),
    }
    metrics = metrics_by_mode.get(mode) or (primary_metric,)
    c_items = _index_validation(candidate_val.get("items"), metrics)
    p_items = _index_validation(parent_val.get("items"), metrics)
    if not c_items or set(c_items.keys()) != set(p_items.keys()):
        raise ValueError("Validation item sets must be nonempty and aligned")
    if candidate_val.get("run_id") != parent_val.get("run_id"):
        raise ValueError("Validation runs differ")
    _check_coverage(candidate_val, c_items)
    _check_coverage(parent_val, p_items)

    keys = sorted(c_items.keys())
    c_ungraded = sum(1 for key in keys if (c_items.get(key) or {}).get("status") != "graded")
    p_ungraded = sum(1 for key in keys if (p_items.get(key) or {}).get("status") != "graded")
    if c_ungraded or p_ungraded:
        return Decision(
            False,
            _encode_compact(
                dict(
                    mode=mode,
                    stage="ungraded_facility_guard",
                    parent_ungraded=p_ungraded,
                    candidate_ungraded=c_ungraded,
                    accepted=False,
                )
            ),
        )

    if mode == "official":
        c_off = _score_mean(c_items, keys, primary_metric, 0.0)
        p_off = _score_mean(p_items, keys, primary_metric, 0.0)
        delta = c_off - p_off
        accepted = (delta > tol) if strict else (delta >= -tol)
        return Decision(
            accepted,
            _encode_compact(
                dict(
                    mode=mode,
                    stage="official_mean",
                    parent=round(p_off, 6),
                    candidate=round(c_off, 6),
                    accepted=accepted,
                )
            ),
        )

    if mode == "self":
        return _decide_self_mode(c_items, p_items, keys, strict=strict, tol=tol)

    regressions = _count_official_regressions(c_items, p_items, keys)
    if max_official_regressions is not None and regressions > max_official_regressions:
        return Decision(
            False,
            _encode_compact(dict(mode=mode, stage="official_regression_cap", regressions=regressions, accepted=False)),
        )

    nat_metric = primary_metric if primary_metric != "native_pass" else "native_pass"
    c_nat = _score_mean(c_items, keys, nat_metric, 0.0)
    p_nat = _score_mean(p_items, keys, nat_metric, 0.0)
    q_weight = float(quality_weight)
    if (max_quality_regression is not None or q_weight > 0.0) and not _checks_ready(keys, c_items, p_items):
        return Decision(False, _encode_compact(dict(mode=mode, stage="judgment_incomplete", accepted=False)))
    if max_quality_regression is not None:
        c_qual = _quality_mean(c_items, keys)
        p_qual = _quality_mean(p_items, keys)
        if p_qual - c_qual > float(max_quality_regression) + tol:
            return Decision(
                False,
                _encode_compact(
                    dict(
                        mode=mode,
                        stage="quality_regression_cap",
                        parent=round(p_qual, 6),
                        candidate=round(c_qual, 6),
                        accepted=False,
                    )
                ),
            )

    if q_weight > 0.0:
        c_qual = _quality_mean(c_items, keys)
        p_qual = _quality_mean(p_items, keys)
        c_joint = (1.0 - q_weight) * c_nat + q_weight * c_qual
        p_joint = (1.0 - q_weight) * p_nat + q_weight * p_qual
        if abs(c_joint - p_joint) > tol:
            accepted = c_joint > p_joint
            return Decision(
                accepted,
                _encode_compact(
                    dict(
                        mode=mode,
                        stage="hybrid_joint_score",
                        parent=round(p_joint, 6),
                        candidate=round(c_joint, 6),
                        parent_official=round(p_nat, 6),
                        candidate_official=round(c_nat, 6),
                        parent_quality=round(p_qual, 6),
                        candidate_quality=round(c_qual, 6),
                        accepted=accepted,
                    )
                ),
            )
    elif abs(c_nat - p_nat) > tol:
        accepted = c_nat > p_nat
        return Decision(
            accepted,
            _encode_compact(
                dict(
                    mode=mode,
                    stage="official_mean",
                    parent=round(p_nat, 6),
                    candidate=round(c_nat, 6),
                    accepted=accepted,
                )
            ),
        )

    if not _checks_ready(keys, c_items, p_items):
        return Decision(False, _encode_compact(dict(mode=mode, stage="judgment_incomplete", accepted=False)))
    c_eff = _score_mean(c_items, keys, "effective_hybrid_progress", 0.0)
    p_eff = _score_mean(p_items, keys, "effective_hybrid_progress", 0.0)
    if abs(c_eff - p_eff) > tol:
        accepted = c_eff > p_eff
        return Decision(
            accepted,
            _encode_compact(
                dict(
                    mode=mode,
                    stage="stepping_stone_progress",
                    parent=round(p_eff, 6),
                    candidate=round(c_eff, 6),
                    accepted=accepted,
                )
            ),
        )

    c_mech = _score_mean(c_items, keys, "mechanism_purity", 1.0)
    p_mech = _score_mean(p_items, keys, "mechanism_purity", 1.0)
    if abs(c_mech - p_mech) > tol:
        accepted = c_mech > p_mech
        return Decision(
            accepted,
            _encode_compact(
                dict(
                    mode=mode,
                    stage="mechanism_purity",
                    parent=round(p_mech, 6),
                    candidate=round(c_mech, 6),
                    accepted=accepted,
                )
            ),
        )

    if candidate_val.get("usage_complete") is not True or parent_val.get("usage_complete") is not True:
        return Decision(not strict, _encode_compact(dict(mode=mode, stage="tie", accepted=not strict)))
    if any("observed_tokens" not in (it.get("scores") or {}) for it in (*c_items.values(), *p_items.values())):
        return Decision(not strict, _encode_compact(dict(mode=mode, stage="tie", accepted=not strict)))
    c_tok = _score_mean(c_items, keys, "observed_tokens", 0.0)
    p_tok = _score_mean(p_items, keys, "observed_tokens", 0.0)
    if c_tok > 0 and p_tok > 0 and abs(c_tok - p_tok) > tol:
        accepted = c_tok < p_tok
        return Decision(
            accepted,
            _encode_compact(
                dict(
                    mode=mode,
                    stage="token_efficiency_tiebreak",
                    parent=round(p_tok, 2),
                    candidate=round(c_tok, 2),
                    accepted=accepted,
                )
            ),
        )

    return Decision(
        not strict,
        _encode_compact(dict(mode=mode, stage="tie", official=round(c_nat, 6), accepted=not strict)),
    )
