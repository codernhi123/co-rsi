"""Explicit numeric permissions; a diagnosis never grants itself new authority."""

import copy
import math

PROMPT_PARAMETER = "orchestrator.operators.optimize.config.repair"


def at(value, path):
    for part in path.split("."):
        value = value[part]
    return value


def flatten(value, prefix="", *, strict=False):
    if not isinstance(value, dict) or not value:
        return {prefix: value}
    result = {}
    for key, item in value.items():
        if not isinstance(key, str) or (strict and "." in key):
            raise ValueError("Configuration keys must be plain path segments")
        result.update(flatten(item, f"{prefix}.{key}" if prefix else key, strict=strict))
    return result


STAGE_OVERRIDE_ROLES = frozenset({"select", "rollout", "diagnose", "optimize", "filter", "gate"})
SCHEDULING_LEAF_PATHS = frozenset(
    {
        "loop.scheduling.parallelism",
        "loop.scheduling.quotas.search.frontier",
        "loop.scheduling.quotas.compute.slots",
        "loop.scheduling.quotas.model.worker_limit",
        "loop.scheduling.quotas.model.target_limit",
        "loop.scheduling.clock_budget.working_timeout_sec",
        "loop.scheduling.clock_budget.wall_timeout_sec",
    }
)


def _prune_empty_placeholders(source: dict, peer: dict) -> dict:
    """Drop empty-dict placeholders in source that expand into nested leaves in peer."""
    result = {}
    for key, val in source.items():
        prefix = key + "."
        if val == {} and any(other.startswith(prefix) for other in peer):
            continue
        result[key] = val
    return result


def effective_baseline(before: dict, path: str):
    """Resolve current effective numeric baseline, deriving implicit Tier-1/2 scheduling defaults."""
    flat = flatten(before)
    if path in flat and type(flat[path]) in (int, float):
        return flat[path]
    parts = path.split(".")
    if len(parts) == 4 and parts[:2] == ["loop", "stage_overrides"] and parts[3] == "timeout":
        return before.get("loop", {}).get("stage_timeout")
    if path in SCHEDULING_LEAF_PATHS:
        from corsi.kernel.scheduling import resolve_scheduling_config

        resolved = resolve_scheduling_config(before.get("loop", {}).get("scheduling") or {})
        mapping = {
            "loop.scheduling.parallelism": resolved.search_frontier,
            "loop.scheduling.quotas.search.frontier": resolved.search_frontier,
            "loop.scheduling.quotas.compute.slots": resolved.compute_slots,
            "loop.scheduling.quotas.model.worker_limit": resolved.model_worker_limit,
            "loop.scheduling.quotas.model.target_limit": resolved.model_target_limit,
            "loop.scheduling.clock_budget.working_timeout_sec": resolved.clock_budget.working_timeout_sec,
            "loop.scheduling.clock_budget.wall_timeout_sec": resolved.clock_budget.wall_timeout_sec,
        }
        return mapping.get(path)
    return flat.get(path)


def allowed_path(path):
    if path == PROMPT_PARAMETER:
        return True
    parts = path.split(".")
    if parts[:1] == ["loop"]:
        if path in {"loop.stage_timeout", "loop.max_retries"} or path in SCHEDULING_LEAF_PATHS:
            return True
        return (
            len(parts) == 4
            and parts[1] == "stage_overrides"
            and parts[2] in STAGE_OVERRIDE_ROLES
            and parts[3] == "timeout"
        )
    return (
        len(parts) == 5
        and parts[:2] == ["orchestrator", "operators"]
        and parts[2] == "rollout"
        and parts[3] == "config"
        and parts[4] in {"batch_size", "num_samples"}
    )


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def canonical_patch(patch, policy):
    """Accept either Recipe nesting or exclusively authorized flat parameter names."""
    if not isinstance(patch, dict):
        raise ValueError("Patch must be a mapping")
    if not any(isinstance(key, str) and "." in key for key in patch):
        return copy.deepcopy(patch)
    if any(key not in policy or not allowed_path(key) for key in patch):
        raise ValueError("Flat patches must contain only authorized parameter names; mixed forms are forbidden")
    result = {}
    for key, value in patch.items():
        if key == PROMPT_PARAMETER and policy[key].get("type") == "prompt":
            from corsi.orchestration.operator.optimize.meta_prompt_repair import validate_repair

            validate_repair(value, policy[key]["max_chars"])
        elif not number(value):
            raise ValueError("Flat patch values must be finite numbers")
        parts, node = key.split("."), result
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        node[parts[-1]] = value
    return result


def validate_policy(policy):
    if not isinstance(policy, dict) or not policy:
        raise ValueError("An explicit nonempty allowlist is required")
    for path, rule in policy.items():
        if not allowed_path(path) or not isinstance(rule, dict):
            raise ValueError(f"Forbidden meta agent parameter: {path}")
        if path == PROMPT_PARAMETER:
            if set(rule) != {"group", "type", "max_chars"} or rule.get("type") != "prompt":
                raise ValueError("Prompt permission needs a group and max_chars at most 300")
            if not isinstance(rule.get("group"), str) or not rule["group"]:
                raise ValueError("Prompt permission needs a group and max_chars at most 300")
            if type(rule.get("max_chars")) is not int:
                raise ValueError("Prompt permission needs a group and max_chars at most 300")
            if not 0 < rule["max_chars"] <= 300:
                raise ValueError("Prompt permission needs a group and max_chars at most 300")
            continue
        if set(rule) - {"group", "min", "max", "max_relative", "step"}:
            raise ValueError("Unknown permission field")
        if not isinstance(rule.get("group"), str) or not rule["group"]:
            raise ValueError("Each permission requires a parameter group")
        if not all(number(rule.get(k)) for k in ("min", "max")):
            raise ValueError("Finite absolute bounds are required")
        if rule["min"] < 0 or rule["min"] > rule["max"]:
            raise ValueError("Invalid parameter bounds")
        if not number(rule.get("max_relative", 0.2)) or not 0 < rule.get("max_relative", 0.2) <= 0.2:
            raise ValueError("Relative change must be between 0 and 20 percent")
        if "step" in rule and (type(rule["step"]) is not int or rule["step"] <= 0):
            raise ValueError("Integer step must be positive")
    return copy.deepcopy(policy)


def check_patch(before, after, patch, policy):
    validate_policy(policy)
    if PROMPT_PARAMETER in policy and at(before, PROMPT_PARAMETER) != at(after, PROMPT_PARAMETER):
        from corsi.orchestration.operator.optimize.meta_prompt_repair import validate_repair

        if before["orchestrator"].get("use") != "default":
            raise ValueError("Prompt repair currently requires the default serial orchestrator")
        binding = before["orchestrator"]["operators"]["optimize"]
        if (binding.get("module"), binding.get("name")) != (
            "corsi.orchestration.operator.optimize.meta_prompt_repair",
            "MetaPromptRepair",
        ):
            raise ValueError("Prompt repair requires the managed MetaPromptRepair operator")
        repair = validate_repair(at(patch, PROMPT_PARAMETER), policy[PROMPT_PARAMETER]["max_chars"])
        expected = copy.deepcopy(before)
        expected["orchestrator"]["operators"]["optimize"]["config"]["repair"] = repair
        if expected != after:
            raise ValueError("Prompt repair cannot include implicit or unrelated changes")
        if patch != {"orchestrator": {"operators": {"optimize": {"config": {"repair": repair}}}}}:
            raise ValueError("Prompt repair must be the only modified parameter")
        return {PROMPT_PARAMETER: dict(before=at(before, PROMPT_PARAMETER), after=repair)}
    raw_old, raw_new = flatten(before), flatten(after)
    old = _prune_empty_placeholders(raw_old, raw_new)
    new = _prune_empty_placeholders(raw_new, raw_old)
    proposed = flatten(patch, strict=True)
    changed = {key for key in old.keys() | new.keys() if old.get(key) != new.get(key)}
    if not changed or len(changed) > 2 or changed != set(proposed):
        raise ValueError("Patch must change one or two effective leaf fields without implicit changes")
    groups = set()
    baseline_values = {}
    for key in changed:
        if key not in policy or key not in new:
            raise ValueError(f"Parameter is not authorized: {key}")
        a = effective_baseline(before, key)
        if a is None:
            raise ValueError(f"Parameter is not authorized: {key}")
        b, rule = new[key], policy[key]
        if not number(a) or not number(b):
            raise ValueError("Parameter type must remain numeric and unchanged")
        allow_int_for_float = (
            key.startswith("loop.scheduling.clock_budget.")
            and key.endswith("_timeout_sec")
            and isinstance(a, float)
            and isinstance(b, int)
            and not isinstance(b, bool)
        )
        same_numeric_kind = isinstance(a, int) == isinstance(b, int)
        if not same_numeric_kind and not allow_int_for_float:
            raise ValueError("Parameter type must remain numeric and unchanged")
        if not rule["min"] <= b <= rule["max"]:
            raise ValueError("Parameter exceeds absolute bounds")
        delta = abs(b - a)
        if isinstance(a, int):
            step = rule.get("step")
            if step is None or delta % step:
                raise ValueError("Integer changes require an explicit discrete step")
            # A single explicitly authorized step permits transitions such as 0 -> 1.
            limit = max(step, abs(a) * rule.get("max_relative", 0.2))
        else:
            limit = abs(a) * rule.get("max_relative", 0.2)
        if delta > limit + 1e-12:
            raise ValueError("Parameter change is too large")
        baseline_values[key] = a
        groups.add(rule["group"])
    if len(groups) != 1:
        raise ValueError("One patch must serve one parameter group")
    return {key: {"before": baseline_values[key], "after": new[key]} for key in sorted(changed)}
