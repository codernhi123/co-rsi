# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Component policy validation and bounded staged edits shared by strategies."""

from corsi.contracts.models import ScopeSpec
from corsi.harness.components import rules, validate_evolution_resources
from corsi.harness.registry import normalize_resource_validator, resource_validator
from corsi.orchestration.scope_limit import allows_open_scope
from corsi.substrate.configuration import fields, integer, text
from corsi.substrate.storage.scope_guard import ScopeGuard


class _Config:
    retry_safe = False
    required_capabilities = ("model",)
    evolution_bindings = ("policy", "declarations")
    allowed_strategies = ("component_rca",)

    @classmethod
    def normalize_config(cls, config, *, base_dir, allowed_strategies=None):
        value = dict(config)
        reference = value.pop("resource_validator", None)
        predecessor = value.pop("resource_backend", None)
        result = fields(value, {}, ("policy", "declarations"))
        if reference is not None or predecessor is not None:
            result["resource_validator"] = normalize_resource_validator(reference, legacy_backend=predecessor)
        result["declarations"] = rules(result["declarations"])
        allowed = cls.allowed_strategies if allowed_strategies is None else allowed_strategies
        source = dict(result["policy"])
        default_budget = 4 if source.get("strategy", allowed[0]) == "component_rca" else None
        policy = fields(
            source,
            dict(
                readonly=[],
                edit_budget=default_budget,
                max_evidence_chars=30000,
                modules={},
                objective="Improve general task solving using Train evidence; never hardcode answers.",
            ),
            ("strategy", "editable"),
        )
        if policy["strategy"] not in allowed:
            allowed_text = ", ".join(allowed)
            raise ValueError(f"Operator {cls.__name__} requires policy.strategy in ({allowed_text})")
        open_scope = allows_open_scope(policy["strategy"])
        validate_evolution_resources(policy, result["declarations"], allow_subtrees=open_scope)
        if not open_scope or policy["edit_budget"] is not None:
            integer(policy["edit_budget"], "edit_budget", 1)
        integer(policy["max_evidence_chars"], "max_evidence_chars", 1)
        text(policy["objective"], "objective")
        result["policy"] = policy
        return result

    def __init__(self, **config):
        allowed_strategies = config.pop("_allowed_strategies", None)
        if allowed_strategies is None:
            config = self.normalize_config(config, base_dir=None)
        else:
            config = self.normalize_config(config, base_dir=None, allowed_strategies=allowed_strategies)
        self.policy, self.declarations = config["policy"], config["declarations"]
        self.validate_resource = resource_validator(config.get("resource_validator"))

    def mapping(self, paths):
        if self.policy["modules"]:
            return {name: sorted(set(paths)) for name, paths in self.policy["modules"].items()}
        from corsi.harness.components import component_for

        editable = self.policy["editable"]
        result = {}
        for item in editable:
            patterns = self.declarations[item] if item in self.declarations else [item]
            guard = ScopeGuard(ScopeSpec(patterns))
            found = sorted(path for path in paths if guard.resolve(path) == "editable")
            if found:
                key = item if item in self.declarations else (component_for(item, self.declarations) or item)
                bucket = result.setdefault(key, [])
                for p in found:
                    if p not in bucket:
                        bucket.append(p)
        if not result:
            raise ValueError("No concrete editable component files are available")
        return result
