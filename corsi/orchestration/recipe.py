# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Compose built-in orchestration policies with the public component loader."""

from collections.abc import Mapping
from copy import deepcopy

from corsi.contracts.recipe import derive_provenance
from corsi.kernel.recipe import RecipeError, ResolvedRecipe
from corsi.orchestration.assembly import (
    configurable_bindings,
    load,
    operator_slots,
    reconcile_orchestrator_config,
)
from corsi.orchestration.presets import expand_preset_mapping
from corsi.orchestration.scope_limit import validate_scope_limit
from corsi.substrate.configuration import ConfigurationError, dedupe_warnings, fields, json_copy


def normalize_recipe(
    mapping,
    *,
    base_dir,
    validation_timeout=20,
    registry=None,
    components=True,
    cancelled=lambda: False,
    normalize_components,
    frozen=False,
):
    try:
        raw_snapshot = deepcopy(dict(mapping) if isinstance(mapping, Mapping) else mapping)
        value = json_copy(dict(mapping) if isinstance(mapping, Mapping) else mapping)
        preset_provenance: dict[str, str] = {}
        if isinstance(value, dict):
            value, _ = expand_preset_mapping(value, preset_provenance, is_agent=False)
        if isinstance(value, dict) and "scope_limit" in value:
            raise ConfigurationError(
                "scope_limit",
                "scope_limit is declared by the algorithm library and cannot be set in a Recipe",
            )
        if isinstance(value, dict):
            if "schema_version" in value:
                value.pop("schema_version")
                raise ConfigurationError(
                    "schema_version",
                    "schema_version is managed internally by run-format.json and must be omitted from user configs",
                )
            if "reward" in value and not frozen:
                from .reward import expand_reward

                expand_reward(value)
            target = value.get("target")
            if isinstance(target, dict) and "kind" in target:
                kind = target.pop("kind")
                if kind != "workspace":
                    raise ConfigurationError("target.kind", f"Expected 'workspace', got {kind!r}")
        value = fields(
            value,
            dict(worker=None, trainer=None, loop={}, experience=None, observability={}, execution=None),
            ("name", "target", "scope", "orchestrator", "evaluation"),
        )
        flow = fields(value.pop("orchestrator"), dict(use="default", config={}), ("operators",))
        execution = value.pop("execution")
        if execution is not None:
            from .execution import normalize_execution

            execution = normalize_execution(execution, base_dir=base_dir, frozen=frozen)
            if flow["use"] != "default":
                raise ConfigurationError("execution", "Independent scheduling requires the default six-stage workflow")
        entry = load(flow["use"])
        operators = flow["operators"]
        extra_frozen = {}
        if frozen and isinstance(operators, dict):
            extra_frozen = {key: operators.pop(key) for key in tuple(operators) if key.startswith("stage.")}
        frozen_fixed = {}
        if frozen and isinstance(operators, dict):
            _, fixed = operator_slots(flow["use"])
            frozen_fixed = {stage: value for stage, value in operators.items() if stage in fixed}
            operators = {stage: value for stage, value in operators.items() if stage not in fixed}
        required, fixed = configurable_bindings(flow["use"], operators)
        operators = {**operators, **fixed}
        options = reconcile_orchestrator_config(flow["use"], entry, flow["config"], frozen=frozen)
        validate = getattr(entry, "validate_recipe", None)
        if validate is not None:
            validate(options, worker=value["worker"])
        from corsi.harness.worker_options import configure_recipe_editor

        configure_recipe_editor(value, operators)
        if not frozen:
            derive = getattr(entry, "derive_operator_defaults", None)
            if callable(derive):
                derive(value.get("scope"), operators)
        if not frozen and isinstance(value.get("scope"), Mapping):
            validate_scope = getattr(entry, "validate_scope", None)
            if validate_scope is not None:
                validate_scope(options, value["scope"])
            validate_scope_limit(flow["use"], value["scope"], operators=operators)
        extra_ops, extra_kinds = {}, {}
        extract_extra = getattr(entry, "extract_stage_operators", None)
        if extract_extra is not None:
            extra_ops, extra_kinds = extract_extra(options)
            for key, binding in extra_ops.items():
                operators[key] = extra_frozen.get(key, binding)
        if extra_frozen.keys() - extra_ops.keys():
            raise ConfigurationError("orchestrator.operators", "Unknown frozen stage binding")
        value["operators"] = operators
    except (ConfigurationError, TypeError, ValueError) as exc:
        path = getattr(exc, "path", "orchestrator")
        raise RecipeError([dict(path=path, reason=getattr(exc, "reason", str(exc)))]) from None

    def location(path):
        return "orchestrator." + path if path.startswith("operators.") else path

    try:
        resolved = normalize_components(
            value,
            base_dir=base_dir,
            validation_timeout=validation_timeout,
            registry=registry,
            components=components,
            cancelled=cancelled,
            operator_kinds={**getattr(entry, "operator_kinds", {}), **extra_kinds},
            required_operators=(*required, *fixed, *extra_ops),
        )
    except RecipeError as exc:
        raise RecipeError([dict(row, path=location(row["path"])) for row in exc.errors]) from None
    config = resolved.config
    if execution is not None:
        from .execution import validate_execution

        try:
            validate_execution(execution, config["loop"])
        except ConfigurationError as exc:
            raise RecipeError([dict(path="execution." + exc.path, reason=exc.reason)]) from None
        config["execution"] = execution
    for stage in config["loop"].get("stage_overrides", {}):
        if stage not in operators:
            raise RecipeError(
                [dict(path=f"loop.stage_overrides.{stage}", reason="Stage is not called by this orchestrator")]
            )
    validate_loop = getattr(entry, "validate_loop", None)
    if validate_loop is not None:
        try:
            validate_loop(options, config["loop"])
        except (ConfigurationError, ValueError) as exc:
            raise RecipeError([dict(path="orchestrator.config", reason=str(exc))]) from None
    operators = config.pop("operators")
    for stage, value in frozen_fixed.items():
        actual = operators[stage]
        # The CLI first resolves data without running component checks. At
        # that point the component's own metering declaration is still absent.
        expected = (
            actual
            if not isinstance(value, dict) or "metering" in value
            else {key: item for key, item in actual.items() if key != "metering"}
        )
        if value != expected:
            raise RecipeError(
                [
                    dict(
                        path=f"orchestrator.operators.{stage}",
                        reason="Frozen fixed implementation differs from the current binding",
                    )
                ]
            )
    sync = getattr(entry, "sync_resolved_stage_operators", None)
    if sync is not None:
        options = sync(options, operators)
    config["orchestrator"] = dict(use=flow["use"], config=options, operators=operators)
    provenance = derive_provenance(raw_snapshot, config, initial=preset_provenance)
    return ResolvedRecipe(
        config,
        {location(k): v for k, v in resolved.implementations.items()},
        base_dir=resolved.base_dir,
        input_resources=None
        if resolved.input_resources is None
        else {location(k): v for k, v in resolved.input_resources.items()},
        warnings=dedupe_warnings(resolved.warnings),
        provenance=provenance,
    )
