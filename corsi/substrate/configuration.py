# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Small shared checks for component-owned configuration."""

import copy

from corsi.contracts.recipe import (
    ConfigurationError as ConfigurationError,
)
from corsi.contracts.recipe import (
    config_warning as config_warning,
)
from corsi.contracts.recipe import (
    dedupe_warnings as dedupe_warnings,
)
from corsi.contracts.recipe import (
    fields as fields,
)
from corsi.contracts.recipe import (
    format_warning as format_warning,
)
from corsi.contracts.recipe import (
    integer as integer,
)
from corsi.contracts.recipe import (
    json_copy as json_copy,
)
from corsi.contracts.recipe import (
    number as number,
)
from corsi.contracts.recipe import (
    text as text,
)


def stage_overrides(value, default, *, extra_stages=()):
    """Validate overrides and canonicalize inherited timeouts."""
    number(default, "stage_timeout")
    if isinstance(extra_stages, (str, bytes)):
        raise TypeError("extra_stages must be a collection of stage names, not a string")
    stages = {"select", "rollout", "diagnose", "optimize", "filter", "gate"} | {
        stage for stage in extra_stages if isinstance(stage, str) and stage.strip()
    }
    if not isinstance(value, dict):
        raise ConfigurationError("stage_overrides", "Expected a mapping")
    result = {}
    for stage, override in value.items():
        path = f"stage_overrides.{stage}"
        if stage not in stages:
            raise ConfigurationError(path, "Unknown stage")
        try:
            entry = fields(override, {}, required=("timeout",))
            number(entry["timeout"], "timeout")
        except ConfigurationError as exc:
            raise ConfigurationError(f"{path}.{exc.path}".rstrip("."), exc.reason) from exc
        if entry["timeout"] != default:
            result[stage] = entry
    return result


def active_reference(config, path):
    """Zero-attempt runs never dispatch Worker or experience model work."""
    return not (
        config.get("loop", {}).get("max_attempts") == 0
        and any(path == prefix or path.startswith(prefix + ".") for prefix in ("worker", "experience"))
    )


def _check_str_keys(node):
    if isinstance(node, dict):
        if any(not isinstance(k, str) for k in node):
            raise ConfigurationError("scheduling", "Expected a string-keyed mapping")
        for item in node.values():
            _check_str_keys(item)


def scheduling_options(value):
    """Validate and resolve 3-tier progressive scheduling configuration."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigurationError("scheduling", "Expected a string-keyed mapping")
    _check_str_keys(value)
    from corsi.substrate.execution.config_mapping import PROFILES, resolve_scheduling_config

    allowed = {
        "parallelism",
        "profile",
        "devices",
        "quotas",
        "max_staleness",
        "clock_budget",
    }
    unknown = set(value) - allowed
    if unknown:
        raise ConfigurationError("scheduling." + sorted(unknown)[0], "Unknown field")
    if "profile" in value and value["profile"] not in PROFILES:
        raise ConfigurationError("scheduling.profile", f"Expected one of {sorted(PROFILES)}")
    try:
        resolve_scheduling_config(value)
    except (ValueError, TypeError, AttributeError) as exc:
        raise ConfigurationError("scheduling", str(exc)) from exc
    return copy.deepcopy(value)


def merge_recipe_mapping(base, override, path=()):
    """Deep-merge a recipe/experiment override while replacing identity-changing sections atomically."""
    if path in (("scope", "modules"), ("target", "components")):
        return copy.deepcopy(override)
    both_mappings = isinstance(base, dict) and isinstance(override, dict)
    if both_mappings and path == ("evaluation", "benchmark"):
        identity_keys = {"use", "module", "name", "variant"}
        if any(override[key] != base.get(key) for key in identity_keys & override.keys()):
            identity = {}
            if set(override) & identity_keys == {"variant"}:
                identity["use"] = base.get("use")
            return dict(identity, **copy.deepcopy(override))
    if both_mappings and path == ("orchestrator", "operators", "optimize", "config", "agent"):
        if "backend" in override and override["backend"] != base.get("backend"):
            return copy.deepcopy(override)
    operator_binding = len(path) == 3 and path[:2] == ("orchestrator", "operators")
    if operator_binding and isinstance(override, dict) and set(override) & {"use", "module", "name"}:
        return copy.deepcopy(override)
    if not isinstance(base, dict) or not isinstance(override, dict):
        return copy.deepcopy(override)
    result = copy.deepcopy(base)
    for key, value in override.items():
        result[key] = merge_recipe_mapping(result[key], value, path + (key,)) if key in result else copy.deepcopy(value)
    return result


_merge = merge_recipe_mapping
