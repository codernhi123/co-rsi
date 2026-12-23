"""Strict native-correctness admission; does not mutate version state."""

import math

from corsi.contracts.models import Decision


def admit(candidate_val, parent_val, *, pairwise, ctx):
    for report in (candidate_val, parent_val):
        if (
            report.get("split") != "val"
            or report.get("complete") is not True
            or not isinstance(report.get("conditions"), dict)
            or not report["conditions"]
        ):
            raise ValueError("Complete same-condition validation reports required")
        score = report.get("metrics", {}).get("correct")
        if (
            not (isinstance(score, (int, float)) and not isinstance(score, bool))
            or not math.isfinite(score)
            or not 0 <= score <= 1
        ):
            raise ValueError("Invalid native correctness metric")
    if candidate_val["conditions"] != parent_val["conditions"]:
        raise ValueError("Cannot compare different native evaluation conditions")
    child, parent = candidate_val["metrics"]["correct"], parent_val["metrics"]["correct"]
    if child != 1:
        return Decision(False, "native_tests_not_all_passed")
    return Decision(child > parent, "native_correctness_improved" if child > parent else "no_correctness_improvement")
