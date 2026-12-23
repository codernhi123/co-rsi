# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Trusted component declarations, resolved without depending on harness registries."""

import re
from itertools import combinations

import yaml

from corsi.contracts.models import ScopeSpec, validate_relative_path
from corsi.substrate.storage.scope_guard import ScopeGuard

CATEGORIES = frozenset({"prompt", "skill", "tool", "plugin", "code", "config"})


class Loader(yaml.SafeLoader):
    pass


def _mapping(loader, node):
    result = {}
    for key, value in node.value:
        key = loader.construct_object(key, deep=True)
        if not isinstance(key, str) or key in result:
            raise ValueError("Resource YAML keys must be unique strings")
        result[key] = loader.construct_object(value, deep=True)
    return result


Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def read_yaml(content):
    loader = Loader(content)
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def _covers(upper, lower):
    if "*" not in lower:
        return ScopeGuard(ScopeSpec([upper])).resolve(lower) == "editable"
    return upper == lower or (upper.endswith("/**") and lower.startswith(upper[:-2]))


def _overlap(left, right):
    if _covers(left, right) or _covers(right, left):
        return True
    for glob, directory in ((left, right), (right, left)):
        parts = directory.split("/")
        if glob == "skills/*/SKILL.md" and len(parts) == 3:
            if parts[0] == "skills" and parts[-1] == "**":
                return True
    return False


def rules(value):
    if not isinstance(value, dict) or not value:
        raise ValueError("components must be a nonempty mapping")
    result = {}
    for name, paths in value.items():
        invalid_component = "Components require distinct names and nonempty path lists"
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", name):
            raise ValueError(invalid_component)
        if name not in CATEGORIES:
            allowed = ", ".join(sorted(CATEGORIES))
            raise ValueError(f"Unknown component category {name!r}; expected one of: {allowed}")
        if not isinstance(paths, list) or not paths or any(not isinstance(p, str) for p in paths):
            raise ValueError(invalid_component)
        if len(paths) != len(set(paths)):
            raise ValueError(invalid_component)
        for path in paths:
            validate_relative_path(path)
            if "*" in path and path not in ("skills/*/SKILL.md", "codex-rs/core/src/session/**/*.rs"):
                if not path.endswith("/**") or "*" in path[:-3]:
                    raise ValueError(f"Unsupported resource path: {path}")
            if path == "components.yaml":
                raise ValueError("The frozen component declaration is not editable: " + path)
        ScopeGuard(ScopeSpec(paths))
        result[name] = list(paths)
    # Ambiguous file ownership would make permissions and transfer misleading.
    for paths, other in combinations(result.values(), 2):
        for left in paths:
            for right in other:
                if _overlap(left, right):
                    raise ValueError(f"Component paths overlap: {left} and {right}")
    return result


def snapshot_rules(files):
    """Transfers and reports use the declaration frozen in the run's root."""
    return rules(read_yaml(files["components.yaml"].content))


def component_for(path, declarations):
    for name, paths in rules(declarations).items():
        if ScopeGuard(ScopeSpec(paths)).resolve(path) == "editable":
            return name
    return None


def component_names(value, label, *, allow_empty=False, declarations):
    supported = rules(declarations)
    error = label + " must contain distinct declared resources: " + ", ".join(supported)
    if not isinstance(value, list) or any(not isinstance(item, str) or item not in supported for item in value):
        raise ValueError(error)
    if len(set(value)) != len(value) or (not value and not allow_empty):
        raise ValueError(error)
    return value


__all__ = [
    "CATEGORIES",
    "Loader",
    "_covers",
    "_overlap",
    "component_for",
    "component_names",
    "read_yaml",
    "rules",
    "snapshot_rules",
]
