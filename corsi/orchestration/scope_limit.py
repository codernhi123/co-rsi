# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Algorithm-level scope_limit loading and unified enforcement."""

from collections.abc import Mapping
from functools import cache
from importlib.resources import files

import yaml

from corsi.contracts.models import ScopeSpec
from corsi.contracts.recipe import orchestrator_ref
from corsi.harness.components import CATEGORIES, evolution_categories
from corsi.orchestration.orchestrator import BUILTINS
from corsi.substrate.configuration import ConfigurationError, fields
from corsi.substrate.storage.scope_guard import ScopeGuard


def _algorithm_recipes():
    recipes = {}
    for use, module_name in BUILTINS.items():
        parts = module_name.split(".")
        if len(parts) >= 3 and parts[0] == "corsi" and parts[1] == "algorithm":
            recipes[use] = parts[2]
    return recipes


ALGORITHM_RECIPES = _algorithm_recipes()


def validate_scope_limit_declaration(raw, *, source="scope_limit"):
    """Validate and normalize an algorithm recipe's scope_limit block."""
    if not isinstance(raw, dict):
        raise ValueError(f"{source}: expected a mapping")
    data = fields(raw, {}, ("editable", "readonly"))
    editable = data["editable"]
    is_cat_list = isinstance(editable, list) and bool(editable)
    valid_items = is_cat_list and all(isinstance(item, str) and item in CATEGORIES for item in editable)
    if editable == "any":
        norm_editable = "any"
    elif valid_items and len(editable) == len(set(editable)):
        norm_editable = list(editable)
    else:
        allowed = ", ".join(sorted(CATEGORIES))
        raise ValueError(f"{source}.editable: expected 'any' or nonempty distinct categories from [{allowed}]")

    readonly = data["readonly"]
    if readonly == "any":
        norm_readonly = "any"
    elif (
        isinstance(readonly, list)
        and all(isinstance(item, str) and item in CATEGORIES for item in readonly)
        and len(readonly) == len(set(readonly))
    ):
        norm_readonly = list(readonly)
    else:
        allowed = ", ".join(sorted(CATEGORIES))
        raise ValueError(f"{source}.readonly: expected 'any' or distinct categories from [{allowed}]")
    return {"editable": norm_editable, "readonly": norm_readonly}


@cache
def _load_builtin_scope_limit(use: str) -> dict | None:
    algo = ALGORITHM_RECIPES.get(use)
    if algo is None:
        return None
    resource = files("corsi.algorithm").joinpath(algo, "recipe.yaml")
    doc = yaml.safe_load(resource.read_bytes())
    if not isinstance(doc, dict) or "scope_limit" not in doc:
        raise ValueError(f"corsi/algorithm/{algo}/recipe.yaml is missing scope_limit")
    return validate_scope_limit_declaration(doc["scope_limit"], source=f"{algo}.scope_limit")


def load_scope_limit(ref) -> dict | None:
    """Return the registered scope_limit for an algorithm orchestrator, or None."""
    parsed = orchestrator_ref(ref)
    if parsed.is_external:
        from corsi.orchestration.assembly import load

        entry = load(parsed)
        raw = getattr(entry, "scope_limit", None)
        if isinstance(raw, Mapping):
            return validate_scope_limit_declaration(dict(raw), source=f"{parsed.display_name}.scope_limit")
        return None
    return _load_builtin_scope_limit(parsed.use)


def allows_open_scope(ref) -> bool:
    """Return True if the orchestrator recipe permits arbitrary editable categories and subtrees."""
    limit = load_scope_limit(ref)
    return limit is not None and limit["editable"] == "any"


def validate_scope_limit(
    ref,
    scope,
    *,
    declarations=None,
    operators=None,
    editable_categories=None,
    readonly_categories=None,
):
    """Validate an effective scope against the algorithm's registered scope_limit."""
    parsed = orchestrator_ref(ref)
    label = parsed.display_name
    limit = load_scope_limit(parsed)
    if limit is None:
        return

    if declarations is not None:
        ed_cats = (
            list(editable_categories)
            if editable_categories is not None
            else evolution_categories(scope.get("editable", ()), declarations)
        )
        ro_cats = (
            list(readonly_categories)
            if readonly_categories is not None
            else evolution_categories(scope.get("readonly", ()), declarations)
        )
        if limit["editable"] != "any":
            disallowed = [c for c in ed_cats if c is None or c not in limit["editable"]]
            if disallowed:
                names = ", ".join(str(c) for c in disallowed)
                raise ConfigurationError(
                    "scope.editable",
                    f"{names} exceeds {label} scope_limit {limit['editable']}",
                )
        if limit["readonly"] != "any":
            disallowed = [c for c in ro_cats if c is None or c not in limit["readonly"]]
            if disallowed:
                names = ", ".join(str(c) for c in disallowed)
                raise ConfigurationError(
                    "scope.readonly",
                    f"{names} exceeds {label} scope_limit {limit['readonly']}",
                )
        return

    # Direct Recipe path (no Harness declarations)
    if limit["readonly"] == [] and scope.get("readonly"):
        raise ConfigurationError("scope.readonly", f"{label} does not permit readonly resources")

    if limit["editable"] != "any" and any(p == "**" for p in scope.get("editable", ())):
        raise ConfigurationError(
            "scope.editable",
            f"{label} scope_limit {limit['editable']} does not permit unbounded '**' patterns",
        )

    guard = ScopeGuard(
        ScopeSpec(
            scope.get("editable", []),
            scope.get("readonly", []),
            scope.get("no_access", []),
        )
    )
    for stage in ("diagnose", "optimize"):
        obj = (operators or {}).get(stage, {}).get("config", {}).get("optimization_object")
        if isinstance(obj, dict) and "paths" in obj:
            paths = obj["paths"]
            invalid_path = any(not isinstance(p, str) or guard.resolve(p) != "editable" for p in paths)
            if not isinstance(paths, list) or invalid_path:
                raise ConfigurationError(
                    f"orchestrator.operators.{stage}.config.optimization_object.paths",
                    "Optimization object paths must be editable within scope",
                )
