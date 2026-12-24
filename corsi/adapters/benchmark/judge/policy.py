# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Task-configured admission over formal metrics; no version-state writes."""

from corsi.contracts.models import Decision
from corsi.kernel.evaluation.admission import admit_dataset, finite


def admit(
    candidate_val,
    parent_val,
    *,
    pairwise,
    ctx,
    primary_metric="quality_lower_bound",
    direction="maximize",
    min_improvement=0.0,
    minimums=None,
    maximums=None,
    regression_limits=None,
    require_pairwise=False,
    improvement="metric",
    statistics=None,
):
    _ = ctx
    if statistics is not None:
        from .statistical import validate

        validate(statistics)
    minimums = {} if minimums is None else minimums
    maximums = {} if maximums is None else maximums
    regression_limits = {} if regression_limits is None else regression_limits
    if (
        direction not in {"maximize", "minimize"}
        or improvement not in {"metric", "pairwise"}
        or not isinstance(require_pairwise, bool)
    ):
        raise ValueError("Invalid comparison policy")
    bad_metric = not isinstance(primary_metric, str) or not primary_metric
    if bad_metric or not finite(min_improvement) or min_improvement < 0:
        raise ValueError("Invalid primary metric or improvement threshold")
    for mapping in (minimums, maximums):
        if not isinstance(mapping, dict) or any(
            not isinstance(key, str) or not key or not finite(val) for key, val in mapping.items()
        ):
            raise ValueError("Invalid metric bound")
    if not isinstance(regression_limits, dict):
        raise ValueError("Invalid regression limits")
    for rule in regression_limits.values():
        if not isinstance(rule, dict) or set(rule) != {"direction", "tolerance"}:
            raise ValueError("Invalid regression rule")
        tol_val = rule.get("tolerance")
        if rule.get("direction") not in {"maximize", "minimize"} or not finite(tol_val) or tol_val < 0:
            raise ValueError("Invalid regression rule")
    keys = {primary_metric, *minimums, *maximums, *regression_limits}
    for report in (candidate_val, parent_val):
        if report.get("split") != "val" or report.get("complete") is not True:
            raise ValueError("Complete formal Validation report required")
        cond_val = report.get("conditions")
        if not isinstance(cond_val, dict) or not cond_val:
            raise ValueError("Complete formal Validation report required")
        rep_metrics = report.get("metrics")
        if not isinstance(rep_metrics, dict) or any(not finite(rep_metrics.get(key)) for key in keys):
            raise ValueError("Missing or invalid policy metric")
    if candidate_val.get("conditions") != parent_val.get("conditions"):
        raise ValueError("Comparison conditions differ")
    child = candidate_val.get("metrics") or {}
    parent = parent_val.get("metrics") or {}
    # Declared hard-check results cannot be disabled by omitting a task bound.
    for key in ("native_pass", "required_pass", "checks.required_pass"):
        if key in child or key in parent:
            if not finite(child.get(key)) or child.get(key) != 1:
                return Decision(False, "required_check_not_passed:" + key)
    for key in ("judgment_ready", "checks.judgment_ready"):
        if key in child or key in parent:
            if any(not finite(metrics_map.get(key)) or metrics_map.get(key) != 1 for metrics_map in (child, parent)):
                return Decision(False, "judgment_incomplete:" + key)
    if any(child.get(key, 0) < val for key, val in minimums.items()) or any(
        child.get(key, 0) > val for key, val in maximums.items()
    ):
        return Decision(False, "required_metric_bound_not_met")
    for key, rule in regression_limits.items():
        sign = 1 if rule.get("direction") == "maximize" else -1
        delta = (child.get(key, 0) - parent.get(key, 0)) * sign
        if delta < -float(rule.get("tolerance", 0)):
            return Decision(False, "regression_limit_exceeded:" + key)
    if pairwise is not None or require_pairwise or improvement == "pairwise":
        if not isinstance(pairwise, dict) or pairwise.get("outcome") != "candidate_win":
            return Decision(False, "pairwise_does_not_support_candidate")
    delta = (child.get(primary_metric, 0) - parent.get(primary_metric, 0)) * (1 if direction == "maximize" else -1)
    passed = (delta > 0 and delta >= min_improvement) if improvement == "metric" else True
    if statistics is not None:
        from .checks import encode
        from .statistical import compare

        summary = compare(parent_val, candidate_val, primary_metric, direction, statistics)
        supported = summary.get("status") == "ok" and summary.get("lower", 0) > 0
        supported = supported and summary.get("lower", 0) >= min_improvement
        return Decision(
            passed and supported,
            ("statistical_improvement:" if passed and supported else "statistical_improvement_not_established:")
            + encode(summary),
        )
    return Decision(passed, "policy_improvement" if passed else "no_required_improvement")


__all__ = ["admit", "admit_dataset", "finite"]
