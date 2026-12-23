# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Require primary gain, solved-task retention, optional slice/calibration bounds, and cost cap."""

import math

from corsi.contracts.interfaces import GateOperator
from corsi.contracts.models import Decision
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.shared.score_interpretation import (
    cost,
    direction,
    fraction,
    gain,
    solved,
)
from corsi.substrate.configuration import fields, number, text


def _max_slice_drop(candidate_val: dict, parent_val: dict, metric: str) -> float:
    cand_fb = {
        (row["task_id"], row.get("repetition", 0)): row.get("public_feedback", {})
        for row in candidate_val.get("public_feedback") or ()
    }
    if not cand_fb:
        return 0.0
    parent_scores = {
        (item["task_id"], item.get("repetition", 0)): float(item["scores"][metric])
        for item in parent_val.get("items") or ()
        if item.get("status") == "graded" and metric in (item.get("scores") or {})
    }
    cand_scores = {
        (item["task_id"], item.get("repetition", 0)): float(item["scores"][metric])
        for item in candidate_val.get("items") or ()
        if item.get("status") == "graded" and metric in (item.get("scores") or {})
    }
    by_slice: dict[str, list[tuple[float, float]]] = {}
    for key, fb in cand_fb.items():
        cat = fb.get("category")
        if isinstance(cat, str) and key in parent_scores and key in cand_scores:
            by_slice.setdefault(cat, []).append((parent_scores[key], cand_scores[key]))
    worst_drop = 0.0
    for pairs in by_slice.values():
        if not pairs:
            continue
        p_mean = sum(p for p, _ in pairs) / len(pairs)
        c_mean = sum(c for _, c in pairs) / len(pairs)
        worst_drop = max(worst_drop, p_mean - c_mean)
    return worst_drop


class RetentionCostGate(GateOperator):
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(
            config,
            dict(
                max_single_slice_drop=None,
                max_calibration_error=None,
            ),
            ("cost_metric", "success_threshold", "min_retention", "min_gain", "max_cost"),
        )
        # Keep default optional fields absent so existing frozen Recipe identities stay identical.
        if result["max_single_slice_drop"] is None:
            result.pop("max_single_slice_drop")
        if result["max_calibration_error"] is None:
            result.pop("max_calibration_error")
        cls(**result)
        return result

    def __init__(
        self,
        cost_metric,
        success_threshold,
        min_retention,
        min_gain,
        max_cost,
        *,
        max_single_slice_drop=None,
        max_calibration_error=None,
    ):
        self.cost_metric = text(cost_metric, "cost_metric")
        self.success_threshold = number(success_threshold, "success_threshold", -math.inf)
        self.min_retention = fraction(min_retention, "min_retention")
        self.min_gain = number(min_gain, "min_gain", 0, inclusive=True)
        self.max_cost = number(max_cost, "max_cost", 0, inclusive=True)
        self.max_single_slice_drop = (
            fraction(max_single_slice_drop, "max_single_slice_drop") if max_single_slice_drop is not None else None
        )
        self.max_calibration_error = (
            number(max_calibration_error, "max_calibration_error", 0, inclusive=True)
            if max_calibration_error is not None
            else None
        )

    def decide(self, candidate_val, parent_val, ctx):
        for report in (candidate_val, parent_val):
            if report["split"] != "val" or not report["complete"] or not report.get("items"):
                raise InvalidOperatorOutput("Retention requires complete per-task Validation scores")
        if candidate_val["conditions"] != parent_val["conditions"]:
            raise InvalidOperatorOutput("Incomparable Validation conditions")
        metric = ctx.config.get("primary_metric")
        parent_solved = solved(parent_val, metric, self.success_threshold, direction(ctx))
        candidate_solved = solved(candidate_val, metric, self.success_threshold, direction(ctx))
        retention = len(parent_solved & candidate_solved) / len(parent_solved) if parent_solved else 1.0
        values = [cost(r["metrics"], r["conditions"]["metrics"], self.cost_metric) for r in (candidate_val, parent_val)]
        if values[0][1] != values[1][1]:
            raise InvalidOperatorOutput("Incomparable cost units")
        # Failure scoring is not a measurement of target cost.
        if any(item["status"] != "graded" for r in (candidate_val, parent_val) for item in r["items"]):
            raise InvalidOperatorOutput("Target cost is unavailable for failed evaluations")
        improvement = gain(candidate_val, parent_val, ctx)
        accepted = improvement >= self.min_gain and retention >= self.min_retention and values[0][0] <= self.max_cost
        extra_reasons: list[str] = []
        if self.max_single_slice_drop is not None and metric:
            slice_drop = _max_slice_drop(candidate_val, parent_val, metric)
            if slice_drop > self.max_single_slice_drop:
                accepted = False
            extra_reasons.append(f"max_slice_drop={slice_drop:.4f}")
        if self.max_calibration_error is not None:
            tv = candidate_val.get("metrics", {}).get("soft_tv_distance")
            if tv is not None:
                if float(tv) > self.max_calibration_error:
                    accepted = False
                extra_reasons.append(f"soft_tv_distance={float(tv):.4f}")

        reason = f"gain={improvement}; retention={retention}; target_cost={values[0][0]} {values[0][1]}"
        if extra_reasons:
            reason = reason + "; " + "; ".join(extra_reasons)
        return Decision(accepted, reason)
