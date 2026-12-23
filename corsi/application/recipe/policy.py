# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Validate Agent scope boundaries and algorithm scope limits."""

from corsi.application.native_methods import METHOD_FLOWS, METHODS
from corsi.harness.components import evolution_categories, rules, validate_evolution_resources
from corsi.orchestration.scope_limit import allows_open_scope, validate_scope_limit
from corsi.substrate.configuration import fields, integer, text


def normalize_scope(scope, *, strategy, declarations=None, orchestrator=None):
    """Validate canonical scope plus algorithm scope_limit and synthesize operator policy."""
    if not isinstance(scope, dict):
        raise ValueError("scope must be a mapping")
    if not isinstance(strategy, str):
        raise ValueError("Unsupported evolution strategy")
    result = fields(scope, dict(readonly=[], no_access=[], modules={}), ("editable",))
    declared = rules(declarations)
    open_scope = strategy in METHOD_FLOWS and allows_open_scope(METHOD_FLOWS[strategy])
    editable, readonly = validate_evolution_resources(result, declared, allow_subtrees=open_scope)
    result["editable"] = editable
    result["readonly"] = readonly
    if strategy in METHODS:
        ed_cats = evolution_categories(editable, declared)
        ro_cats = evolution_categories(readonly, declared)
        validate_scope_limit(
            METHOD_FLOWS[strategy],
            {"editable": editable, "readonly": readonly},
            declarations=declared,
            editable_categories=ed_cats,
            readonly_categories=ro_cats,
        )
    flow_cfg = (orchestrator or {}).get("config", {}) if isinstance(orchestrator, dict) else {}
    opt_cfg = (
        ((orchestrator or {}).get("operators") or {}).get("optimize", {}).get("config", {})
        if isinstance(orchestrator, dict)
        else {}
    )
    default_objective = (
        "Improve general task solving using Train evidence; never hardcode answers."
        if strategy in ("bounded_patch", "component_rca")
        else "Improve reusable task solving using Train evidence."
    )
    raw_edit_budget = flow_cfg.get("edit_budget")
    if raw_edit_budget is None and "edit_budget" not in flow_cfg:
        edit_budget = None if open_scope else 4
    else:
        edit_budget = raw_edit_budget
    if not open_scope or edit_budget is not None:
        integer(edit_budget, "edit_budget", 1)
    raw_max_evidence = flow_cfg.get("max_evidence_chars")
    max_evidence_chars = 30000 if raw_max_evidence is None else raw_max_evidence
    integer(max_evidence_chars, "max_evidence_chars", 1)
    objective = flow_cfg.get("objective") or opt_cfg.get("objective") or default_objective
    text(objective, "objective")
    return dict(
        result,
        strategy=strategy,
        edit_budget=edit_budget,
        max_evidence_chars=max_evidence_chars,
        objective=objective,
    )
