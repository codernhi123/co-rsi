# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Compose built-in orchestration policies with the public component loader."""

from collections.abc import Mapping
from contextlib import ExitStack
from copy import deepcopy

from corsi.contracts.recipe import OrchestratorRef, derive_provenance, orchestrator_ref
from corsi.kernel.recipe import RecipeError, ResolvedRecipe
from corsi.orchestration.assembly import (
    configurable_bindings,
    load,
    operator_slots,
    reconcile_orchestrator_config,
    validate_orchestrator_binding,
)
from corsi.orchestration.presets import expand_preset_mapping
from corsi.orchestration.scope_limit import validate_scope_limit
from corsi.substrate.configuration import ConfigurationError, dedupe_warnings, fields, json_copy
from corsi.substrate.process.pythonpath import (
    WorkspaceImportScope,
    effective_pythonpath_override,
    normalize_pythonpath,
)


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
    pythonpath_override=None,
):
    with ExitStack() as import_stack:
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
                dict(
                    worker=None,
                    trainer=None,
                    loop={},
                    experience=None,
                    observability={},
                    execution=None,
                    pythonpath=None,
                ),
                ("name", "target", "scope", "orchestrator", "evaluation"),
            )
            raw_pythonpath = value.pop("pythonpath")
            pythonpath = None
            effective_override = effective_pythonpath_override(pythonpath_override)
            if effective_override is not None:
                if effective_override:
                    import_stack.enter_context(WorkspaceImportScope(effective_override))
                if isinstance(raw_pythonpath, list) and raw_pythonpath:
                    pythonpath = raw_pythonpath
            elif raw_pythonpath is not None:
                normalized_pythonpath = normalize_pythonpath(raw_pythonpath, base_dir=base_dir)
                if normalized_pythonpath:
                    pythonpath = normalized_pythonpath
                    import_stack.enter_context(WorkspaceImportScope(pythonpath))
            flow = validate_orchestrator_binding(value.pop("orchestrator"), frozen=frozen)
            orch_ref = orchestrator_ref(flow)
            execution = value.pop("execution")
            if execution is not None:
                from .execution import normalize_execution

                execution = normalize_execution(execution, base_dir=base_dir, frozen=frozen)
                if not orch_ref.is_builtin or orch_ref.use != "default":
                    raise ConfigurationError(
                        "execution",
                        "Independent scheduling requires the default six-stage workflow",
                    )
            entry = load(orch_ref, base_dir=base_dir)
            operators = flow["operators"]
            extra_frozen = {}
            if frozen and isinstance(operators, dict):
                extra_frozen = {key: operators.pop(key) for key in tuple(operators) if key.startswith("stage.")}
            frozen_fixed = {}
            if frozen and isinstance(operators, dict):
                _, fixed = operator_slots(orch_ref, base_dir=base_dir)
                frozen_fixed = {stage: val for stage, val in operators.items() if stage in fixed}
                operators = {stage: val for stage, val in operators.items() if stage not in fixed}
            required, fixed = configurable_bindings(orch_ref, operators, base_dir=base_dir)
            operators = {**operators, **fixed}
            if not frozen and orch_ref.is_builtin:
                from corsi.orchestration.registry import algorithm_default_readonly_roles

                for role, default_name in algorithm_default_readonly_roles(orch_ref.use).items():
                    operators.setdefault(role, {"use": default_name, "config": {}})
            options = reconcile_orchestrator_config(
                orch_ref,
                entry,
                flow["config"],
                frozen=frozen,
                base_dir=base_dir,
            )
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
                validate_scope_limit(orch_ref, value["scope"], operators=operators)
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
            extra_readonly = tuple(
                k for k in operators if k not in required and k not in fixed and k not in extra_ops
            )
            component_kwargs = dict(
                base_dir=base_dir,
                validation_timeout=validation_timeout,
                registry=registry,
                components=components,
                cancelled=cancelled,
                operator_kinds={**getattr(entry, "operator_kinds", {}), **extra_kinds},
                required_operators=(*required, *fixed, *extra_ops, *extra_readonly),
            )
            if orch_ref.is_external:
                component_kwargs["orchestrator_check"] = dict(
                    module=orch_ref.module,
                    name=orch_ref.name or "Orchestrator",
                    config=options,
                )
            elif orch_ref.use == "composite":
                sub_checks = []
                for idx, stage in enumerate(options.get("stages") or ()):
                    sub_orch = stage.get("sub_orchestrator") if isinstance(stage, Mapping) else None
                    if isinstance(sub_orch, Mapping) and "module" in sub_orch:
                        sub_checks.append(
                            dict(
                                module=sub_orch["module"],
                                name=sub_orch.get("name") or "Orchestrator",
                                stage_id=stage.get("id", str(idx)),
                                index=idx,
                            )
                        )
                if sub_checks:
                    component_kwargs["sub_orchestrator_checks"] = sub_checks
            resolved = normalize_components(value, **component_kwargs)
        except RecipeError as exc:
            raise RecipeError([dict(row, path=location(row["path"])) for row in exc.errors]) from None
        config = resolved.config
        if pythonpath is not None:
            config["pythonpath"] = pythonpath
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
        for stage, val in frozen_fixed.items():
            actual = operators.get(stage)
            # The CLI first resolves data without running component checks. At
            # that point the component's own metering declaration is still absent.
            expected = (
                actual
                if not isinstance(val, dict) or "metering" in val
                else {key: item for key, item in actual.items() if key != "metering"}
            )
            if val != expected:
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
        if orch_ref.is_external:
            normal_endings = (
                list(flow["normal_endings"])
                if frozen and "normal_endings" in flow
                else list(getattr(entry, "normal_endings", ()))
            )
            orch_fields = OrchestratorRef(
                module=orch_ref.module,
                name=orch_ref.name or "Orchestrator",
                normal_endings=tuple(normal_endings),
            ).to_config_fields()
            config["orchestrator"] = {**orch_fields, "config": options, "operators": operators}
        else:
            config["orchestrator"] = {**orch_ref.to_config_fields(), "config": options, "operators": operators}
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
