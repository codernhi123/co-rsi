# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Example strict admission policy, called through the existing TaskFunctionGate."""

import math

from corsi.contracts.models import Decision


def admit(candidate_val, parent_val, *, pairwise, ctx, min_improvement=0.0):
    if (
        not (isinstance(min_improvement, (int, float)) and not isinstance(min_improvement, bool))
        or not math.isfinite(min_improvement)
        or min_improvement < 0
    ):
        raise ValueError("Minimum improvement must be finite and nonnegative")
    for report in (candidate_val, parent_val):
        if report.get("split") != "val" or report.get("complete") is not True:
            raise ValueError("Admission requires complete formal Validation summaries")
        if not isinstance(report.get("conditions"), dict) or not report["conditions"]:
            raise ValueError("Admission requires explicit comparison conditions")
        for key in ("quality_lower_bound", "required_pass", "judgment_ready", "coverage"):
            value = report["metrics"].get(key)
            if (
                not (isinstance(value, (int, float)) and not isinstance(value, bool))
                or not math.isfinite(value)
                or not 0 <= value <= 1
            ):
                raise ValueError("Missing or invalid judge metric")
    if candidate_val.get("conditions") != parent_val.get("conditions"):
        raise ValueError("Parent and candidate conditions differ")
    child, parent = candidate_val["metrics"], parent_val["metrics"]
    if child["required_pass"] != 1:
        return Decision(False, "mandatory_requirement_not_passed")
    if any(r["judgment_ready"] != 1 or r["coverage"] != 1 for r in (child, parent)):
        return Decision(False, "insufficient_judgment_coverage")
    if pairwise is not None and pairwise.get("outcome") != "candidate_win":
        return Decision(False, "pairwise_does_not_support_candidate")
    delta = child["quality_lower_bound"] - parent["quality_lower_bound"]
    return Decision(
        delta > 0 and delta >= min_improvement,
        "quality_improved" if delta > 0 and delta >= min_improvement else "no_required_improvement",
    )
