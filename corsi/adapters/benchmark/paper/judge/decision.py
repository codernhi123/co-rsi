# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Interpret L1 score reports for the evaluator's early comparison skip."""

REQUIRED_SCORES = ("l1_composite", "l1_valid", "l1_dispersion_flag")
# Not an L2 outcome: the comparison was not run because L1 alone already decides the Gate.
SKIPPED = "skipped"


def l1_verdict(candidate: dict, parent: dict, *, l1_min_delta: float = 0.0):
    """Rules 2-4 (L1 only). Returns the rejection reason, or None when L2 must decide."""
    if l1_min_delta < 0:
        raise ValueError("l1_min_delta must be >= 0")
    for name, s in (("candidate", candidate), ("parent", parent)):
        missing = [k for k in REQUIRED_SCORES if k not in s]
        if missing:
            raise ValueError(f"{name} gate scores missing {missing}")
    if not candidate["l1_valid"] or not parent["l1_valid"]:
        return "abstain:l1_invalid"
    if candidate["l1_dispersion_flag"]:
        return "reject:dispersion"
    # l1_min_delta == 0 is the strict "Composite > Parent" rule
    if candidate["l1_composite"] <= parent["l1_composite"] - l1_min_delta:
        return "reject:composite"
    return None
