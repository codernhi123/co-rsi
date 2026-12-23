"""Task-configured admission over formal metrics; no version-state writes."""

from corsi.contracts.models import Decision

from .checks import finite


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
    if statistics is not None:
        from .statistical import validate

        validate(statistics)
    minimums = {} if minimums is None else minimums
    maximums = {} if maximums is None else maximums
    regression_limits = {} if regression_limits is None else regression_limits
    if (
        direction not in {"maximize", "minimize"}
        or improvement not in {"metric", "pairwise"}
        or not (isinstance(require_pairwise, bool))
    ):
        raise ValueError("Invalid comparison policy")
    if not isinstance(primary_metric, str) or not primary_metric:
        raise ValueError("Invalid primary metric or improvement threshold")
    if not finite(min_improvement) or min_improvement < 0:
        raise ValueError("Invalid primary metric or improvement threshold")
    for mapping in (minimums, maximums):
        if not isinstance(mapping, dict) or any(
            not isinstance(k, str) or not k or not finite(v) for k, v in mapping.items()
        ):
            raise ValueError("Invalid metric bound")
    if not isinstance(regression_limits, dict):
        raise ValueError("Invalid regression limits")
    for rule in regression_limits.values():
        if not isinstance(rule, dict) or set(rule) != {"direction", "tolerance"}:
            raise ValueError("Invalid regression rule")
        if rule["direction"] not in {"maximize", "minimize"} or not finite(rule["tolerance"]):
            raise ValueError("Invalid regression rule")
        if rule["tolerance"] < 0:
            raise ValueError("Invalid regression rule")
    keys = {primary_metric, *minimums, *maximums, *regression_limits}
    for report in (candidate_val, parent_val):
        if report.get("split") != "val" or report.get("complete") is not True:
            raise ValueError("Complete formal Validation report required")
        if not isinstance(report.get("conditions"), dict) or not report["conditions"]:
            raise ValueError("Complete formal Validation report required")
        if not isinstance(report.get("metrics"), dict) or any(not finite(report["metrics"].get(k)) for k in keys):
            raise ValueError("Missing or invalid policy metric")
    if candidate_val["conditions"] != parent_val["conditions"]:
        raise ValueError("Comparison conditions differ")
    child, parent = candidate_val["metrics"], parent_val["metrics"]
    # Declared hard-check results cannot be disabled by omitting a task bound.
    for key in ("native_pass", "required_pass", "checks.required_pass"):
        if key in child or key in parent:
            if not finite(child.get(key)) or child[key] != 1:
                return Decision(False, "required_check_not_passed:" + key)
    for key in ("judgment_ready", "checks.judgment_ready"):
        if key in child or key in parent:
            if any(not finite(m.get(key)) or m[key] != 1 for m in (child, parent)):
                return Decision(False, "judgment_incomplete:" + key)
    if any(child[k] < v for k, v in minimums.items()) or any(child[k] > v for k, v in maximums.items()):
        return Decision(False, "required_metric_bound_not_met")
    for key, rule in regression_limits.items():
        delta = (child[key] - parent[key]) * (1 if rule["direction"] == "maximize" else -1)
        if delta < -rule["tolerance"]:
            return Decision(False, "regression_limit_exceeded:" + key)
    if pairwise is not None or require_pairwise or improvement == "pairwise":
        if not isinstance(pairwise, dict) or pairwise.get("outcome") != "candidate_win":
            return Decision(False, "pairwise_does_not_support_candidate")
    delta = (child[primary_metric] - parent[primary_metric]) * (1 if direction == "maximize" else -1)
    passed = (delta > 0 and delta >= min_improvement) if improvement == "metric" else True
    if statistics is not None:
        from .checks import encode
        from .statistical import compare

        summary = compare(parent_val, candidate_val, primary_metric, direction, statistics)
        supported = summary["status"] == "ok" and summary["lower"] > 0 and summary["lower"] >= min_improvement
        return Decision(
            passed and supported,
            ("statistical_improvement:" if passed and supported else "statistical_improvement_not_established:")
            + encode(summary),
        )
    return Decision(passed, "policy_improvement" if passed else "no_required_improvement")
