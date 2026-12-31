# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Canonical Agent scope compilation into Kernel Scope and operator contracts."""

from copy import deepcopy

from corsi.application.recipe.policy import normalize_scope
from corsi.contracts.models import ScopeSpec, validate_relative_path
from corsi.harness.components import _covers, evolution_categories, rules
from corsi.orchestration.scope_limit import allows_open_scope
from corsi.substrate.configuration import ConfigurationError, config_warning
from corsi.substrate.storage.scope_guard import ScopeGuard

OPTIMIZE_RESOURCE = "corsi.orchestration.operator.optimize.resource_evolution"


def _operator_evolution_bindings(binding, *, stage=None):
    module_name, impl_name = binding.get("module"), binding.get("name")
    missing_impl = not isinstance(module_name, str) or not isinstance(impl_name, str)
    if missing_impl and isinstance(binding.get("use"), str) and stage:
        from corsi.orchestration.registry import RegistryError, builtin_registry

        try:
            entry = builtin_registry().resolve(stage, binding["use"])
            module_name, impl_name = entry.module, entry.implementation
        except RegistryError:
            return ()
    if not isinstance(module_name, str) or not isinstance(impl_name, str):
        return ()
    try:
        from importlib import import_module

        impl = getattr(import_module(module_name), impl_name, None)
    except Exception:
        return ()
    return tuple(getattr(impl, "evolution_bindings", ()) or ())


def _apply_component_strategy_config(stage, supplied, policy, declarations):
    cfg = supplied.setdefault("config", {})
    expected_decl = rules(declarations)
    operator_policy = {key: deepcopy(policy[key]) for key in policy if key != "no_access"}
    if "policy" not in cfg:
        cfg["policy"] = operator_policy
    else:
        raw_policy = cfg["policy"]
        try:
            norm_policy = normalize_scope(
                {
                    "editable": raw_policy.get("editable"),
                    "readonly": raw_policy.get("readonly", []),
                    "modules": raw_policy.get("modules", {}),
                },
                strategy=raw_policy.get("strategy", policy["strategy"]),
                declarations=declarations,
                orchestrator={"config": raw_policy},
            )
            norm_operator_policy = {key: norm_policy[key] for key in norm_policy if key != "no_access"}
        except ValueError as exc:
            raise ConfigurationError(f"orchestrator.operators.{stage}.config.policy", str(exc)) from None
        if norm_operator_policy != operator_policy:
            raise ConfigurationError(f"orchestrator.operators.{stage}.config.policy", "Conflicts with scope")
    if "declarations" not in cfg:
        cfg["declarations"] = expected_decl
    else:
        try:
            norm_decl = rules(cfg["declarations"])
        except ValueError as exc:
            raise ConfigurationError(f"orchestrator.operators.{stage}.config.declarations", str(exc)) from None
        if norm_decl != expected_decl:
            raise ConfigurationError(
                f"orchestrator.operators.{stage}.config.declarations",
                "Conflicts with Harness declarations",
            )


def _reconcile_workspace_validator(workspace, registered):
    if "resource_validator" not in workspace:
        if registered.resource_validator is not None:
            workspace["resource_validator"] = registered.resource_validator
        return
    if workspace["resource_validator"] != registered.resource_validator:
        raise ConfigurationError(
            "orchestrator.operators.optimize.workspace.resource_validator",
            "Conflicts with the selected Harness",
        )


def _warn_missing_instruction(warnings, instruction_file, editable_patterns, editable_entries, declarations):
    if warnings is None or not instruction_file:
        return
    if "prompt" not in evolution_categories(editable_entries, declarations):
        return
    if ScopeGuard(ScopeSpec(editable_patterns)).resolve(instruction_file) != "editable":
        warnings.append(
            config_warning(
                "scope.editable",
                f"Editable scope does not include Target instruction_file '{instruction_file}'; "
                "selected files may not be loaded by Target",
            )
        )


def _target_runtime(profile):
    return (profile.get("target") or {}).get("runtime") or {}


def _target_resources(profile):
    return (profile.get("target") or {}).get("resources", "text")


def _resolve_scope(
    profile,
    policy,
    declarations,
    scope_builder,
    *,
    instruction_file=None,
    backend=None,
    warnings=None,
    staged_files=None,
):
    from corsi.application.native_methods import METHOD_FLOWS, METHODS
    from corsi.harness.components import component_for

    resource_profile = _target_resources(profile)
    runtime = _target_runtime(profile)
    has_explicit_editable_paths = any(item not in declarations for item in policy["editable"])
    module_paths = sorted({p for values in policy["modules"].values() for p in values})

    def _editable_paths(*, default_instruction=False):
        if has_explicit_editable_paths:
            return sorted(set(_expand_entries(policy["editable"], declarations)))
        if module_paths:
            return module_paths
        if default_instruction:
            return [instruction_file]
        return sorted(set(_expand_entries(policy["editable"], declarations)))

    user_no_access = list(policy.get("no_access") or ())
    strategy = policy["strategy"]
    if strategy in METHODS:
        open_scope = allows_open_scope(METHOD_FLOWS[strategy])
        if strategy in ("skillopt", "evo_harness", "skilladam", "memevolve"):
            paths = _editable_paths()
        elif not open_scope:
            if not isinstance(instruction_file, str) or not instruction_file:
                raise ValueError("Target must declare an instruction_file")
            validate_relative_path(instruction_file)
            if "*" in instruction_file or component_for(instruction_file, declarations) != "prompt":
                raise ValueError("Target instruction_file must belong to the prompt component")
            paths = _editable_paths(default_instruction=policy["editable"] == ["prompt"])
            if strategy == "ace":
                if any("*" in p for p in paths):
                    available = _available_files(backend, resource_profile, staged_files=staged_files)
                    if available is not None:
                        guard = ScopeGuard(ScopeSpec(paths))
                        paths = sorted({f for f in available if guard.resolve(f) == "editable"})
                if len(paths) != 1 or any("*" in p for p in paths):
                    raise ConfigurationError(
                        "editable",
                        "ACE maintains a single playbook and requires exactly 1 editable file",
                    )
        else:
            paths = _editable_paths()
        if (open_scope or strategy == "memevolve") and any(not ahe_path_allowed(profile, path) for path in paths):
            raise ValueError("Executable/config resources require trusted_model_gateway")
        readonly = _resolve_readonly_specificity(
            paths,
            _expand_entries(policy["readonly"], declarations),
            backend=backend,
            resource_profile=resource_profile,
            staged_files=staged_files,
        )
        fixed = list(dict.fromkeys([*user_no_access, "components.yaml"]))
        if backend == "jiuwenswarm-source" and open_scope:
            from corsi.application.harness import source_layout_identity
            from corsi.harness.jiuwenswarm.source import (
                BEHAVIOR_LAYOUT,
                TREE_LAYOUT,
                source_paths,
                subtree_exclusions,
                subtree_layout,
            )

            identity = source_layout_identity(runtime)
            layout = identity.get("source_layout")
            subtree = subtree_layout(identity)
            if subtree is not None or layout == TREE_LAYOUT:
                fixed.extend(subtree["exclude"] if subtree is not None else subtree_exclusions())
                if subtree is not None:
                    available = ScopeGuard(ScopeSpec(declarations.get("code", ()), [], fixed))
                    writes = ScopeGuard(ScopeSpec(paths, [], fixed))
                    readonly = sorted(
                        set(readonly)
                        | {
                            path
                            for path in source_paths(identity)
                            if available.resolve(path) == "editable" and writes.resolve(path) != "editable"
                        }
                    )
            elif layout == BEHAVIOR_LAYOUT or isinstance(layout, dict):
                declared_sources = set(source_paths(identity)).intersection(declarations.get("code", ()))
                readonly = sorted(set(readonly) | declared_sources.difference(paths))
        compiled = scope_builder(paths, readonly, fixed)
        _warn_missing_instruction(warnings, instruction_file, compiled["editable"], policy["editable"], declarations)
        return compiled, paths, False

    paths = _editable_paths()
    readonly_paths = _resolve_readonly_specificity(
        paths,
        _expand_entries(policy["readonly"], declarations),
        backend=backend,
        resource_profile=resource_profile,
        staged_files=staged_files,
    )
    expanded = any(not path.startswith(("prompts/", "skills/")) for path in paths)
    if expanded and not runtime.get("trusted_model_gateway"):
        raise ValueError("Executable/config resources require trusted_model_gateway")
    fixed = list(dict.fromkeys([*user_no_access, "components.yaml"]))
    compiled = scope_builder(paths, readonly_paths, fixed)
    _warn_missing_instruction(warnings, instruction_file, compiled["editable"], policy["editable"], declarations)
    return compiled, paths, expanded


def _validate_required_entries(required, visible, *, mandatory=None):
    for path in required:
        if visible.resolve(path) not in ("editable", "readonly"):
            raise ConfigurationError(
                "orchestrator.operators.filter.config.required_entries",
                f"Path {path} is outside the selected Harness Scope",
            )
    if mandatory:
        for path, required_value in mandatory.items():
            if required.get(path) != required_value:
                raise ConfigurationError(
                    "orchestrator.operators.filter.config.required_entries",
                    f"Conflicts with the registered resource {path}",
                )


def _default_required_entries(visible, *, instruction_file, declarations, skill_profile, initial=None):
    required = dict(initial or {})
    prompt = instruction_file or "prompts/system.md"
    if visible.resolve(prompt) in ("editable", "readonly"):
        required[prompt] = True
    elif initial is not None:
        required.pop(prompt, None)
    if visible.resolve("skills/main/SKILL.md") in ("editable", "readonly"):
        if not skill_profile and declarations.get("skill") == ["skills/**"]:
            required["skills/main/SKILL.md"] = True
    elif initial is not None:
        required.pop("skills/main/SKILL.md", None)
    return required


def _reconcile_method_operators(
    operators,
    *,
    policy,
    declarations,
    compiled,
    backend,
    adapted,
    uses_standard,
    harness_fn,
    registry,
):
    visible = ScopeGuard(ScopeSpec(compiled["editable"], compiled["readonly"], compiled["no_access"]))
    for stage, expected_binding in adapted.items():
        supplied = operators.get(stage)
        if not isinstance(supplied, dict):
            continue
        if not uses_standard(stage, supplied):
            if set(_operator_evolution_bindings(supplied, stage=stage)) >= {"policy", "declarations"}:
                _apply_component_strategy_config(stage, supplied, policy, declarations)
            continue
        if stage in ("diagnose", "optimize") and "use" in supplied:
            entry = registry.resolve(stage, supplied.pop("use"))
            supplied["module"] = entry.module
            supplied["name"] = entry.implementation
        cfg = supplied.setdefault("config", {})
        exp_cfg = expected_binding.get("config", {})
        if "optimization_object" in exp_cfg:
            if "optimization_object" not in cfg:
                cfg["optimization_object"] = deepcopy(exp_cfg["optimization_object"])
            else:
                provided_obj = dict(cfg["optimization_object"])
                provided_obj.setdefault("kind", exp_cfg["optimization_object"]["kind"])
                if provided_obj != exp_cfg["optimization_object"]:
                    raise ConfigurationError(
                        f"orchestrator.operators.{stage}.config.optimization_object",
                        "Conflicts with scope",
                    )
        if stage == "diagnose" and "modules" in exp_cfg:
            if "modules" not in cfg and "components" not in cfg:
                cfg["modules"] = deepcopy(exp_cfg["modules"])
            else:
                key = "modules" if "modules" in cfg else "components"
                provided_paths = sorted({p for vals in (cfg.get(key) or {}).values() for p in vals})
                expected_paths = sorted({p for vals in exp_cfg["modules"].values() for p in vals})
                if provided_paths != expected_paths:
                    raise ConfigurationError(
                        f"orchestrator.operators.{stage}.config.{key}",
                        "Conflicts with scope",
                    )
        for key in ("objective", "max_evidence_chars"):
            if key in exp_cfg and key not in cfg:
                cfg[key] = exp_cfg[key]
        if stage == "optimize":
            registered = harness_fn(backend or "liteagent")
            workspace = supplied.setdefault("workspace", {})
            workspace.setdefault("max_operations", policy["edit_budget"])
            _reconcile_workspace_validator(workspace, registered)
        if stage == "filter" and "required_entries" in exp_cfg:
            if "required_entries" not in cfg:
                cfg["required_entries"] = {
                    path: val
                    for path, val in exp_cfg["required_entries"].items()
                    if visible.resolve(path) in ("editable", "readonly")
                }
            elif isinstance(cfg["required_entries"], dict):
                _validate_required_entries(cfg["required_entries"], visible)


def _merge_template_operators(
    method_operators,
    operators,
    *,
    method,
    policy,
    compiled,
    backend,
    instruction_file,
    adapted,
    uses_standard,
    is_liteagent_editor,
    registry,
    harness_fn,
    bind_resource_validator,
    merge_fn,
    validate_binding_fn,
):
    from corsi.orchestration.registry import RegistryError

    visible = ScopeGuard(ScopeSpec(compiled["editable"], compiled["readonly"], compiled["no_access"]))
    defaults = deepcopy(method_operators)
    for stage, original in defaults.items():
        validate_binding_fn(stage, original)
    for stage, supplied in operators.items():
        validate_binding_fn(stage, supplied, partial=True)

    remaining = dict(operators)
    for stage, binding in adapted.items():
        original = defaults.get(stage, {})
        supplied = remaining.get(stage, {})
        selected = supplied if supplied.keys() & {"use", "module", "name"} else original
        if not uses_standard(stage, selected):
            continue
        if stage == "gate" and selected is supplied:
            continue
        remaining.pop(stage, None)
        same_editor = (
            method != "ahe" or stage != "optimize" or is_liteagent_editor(selected) == is_liteagent_editor(original)
        )
        inherited = original if uses_standard(stage, original) and same_editor else {}
        binding = deepcopy(binding)
        if stage in ("diagnose", "optimize"):
            if "use" in selected:
                entry = registry.resolve(stage, selected["use"])
                binding.update(module=entry.module, name=entry.implementation)
            else:
                binding.update(module=selected["module"], name=selected["name"])
        source = inherited.get("config", {})
        override = supplied.get("config", {})
        declaration = supplied if "metering" in supplied else inherited
        if "metering" in declaration:
            binding["metering"] = declaration["metering"]
        native = binding["config"]
        if method == "ahe" and stage == "filter":
            if instruction_file and visible.resolve(instruction_file) not in ("editable", "readonly"):
                native.get("required_entries", {}).pop(instruction_file, None)
        if method in ("gepa", "ace", "evoprompt") and stage in ("diagnose", "optimize"):
            for key in ("components", "modules", "optimization_object"):
                expected_val = native.get("modules" if key == "components" else key)
                if key in override and override[key] != expected_val:
                    raise ConfigurationError(
                        f"orchestrator.operators.{stage}.config.{key}",
                        "Conflicts with the selected Harness",
                    )
                if key in source and source[key] not in (expected_val,):
                    raise ConfigurationError(
                        f"orchestrator.operators.{stage}.config.{key}",
                        "Conflicts with the selected Harness",
                    )
        options = {
            key: value
            for key, value in source.items()
            if not (method in ("gepa", "ace", "evoprompt") and key in ("components", "modules", "optimization_object"))
        }
        override = {
            key: value
            for key, value in override.items()
            if not (method in ("gepa", "ace", "evoprompt") and key in ("components", "modules", "optimization_object"))
        }
        binding["config"] = merge_fn(
            merge_fn(native, options), override, ("orchestrator", "operators", stage, "config")
        )
        if method == "ahe" and stage == "optimize" and not is_liteagent_editor(binding):
            for key in ("agent", "timeout"):
                if key not in binding["config"]:
                    raise ConfigurationError(
                        f"orchestrator.operators.optimize.config.{key}",
                        "Required for AHE command editing",
                    )
        if stage == "optimize":
            registered = harness_fn(backend or "liteagent")
            workspace = dict(max_operations=policy["edit_budget"])
            if registered.resource_validator is not None:
                workspace["resource_validator"] = registered.resource_validator
            workspace_options = merge_fn(inherited.get("workspace", {}), supplied.get("workspace", {}))
            if (
                "resource_validator" in workspace_options
                and workspace_options["resource_validator"] != registered.resource_validator
            ):
                raise ConfigurationError(
                    "orchestrator.operators.optimize.workspace.resource_validator",
                    "Conflicts with the selected Harness",
                )
            binding["workspace"] = merge_fn(workspace, workspace_options)
        defaults[stage] = binding
        if stage == "filter" and isinstance(binding["config"].get("required_entries"), dict):
            _validate_required_entries(
                binding["config"]["required_entries"],
                visible,
                mandatory=native.get("required_entries"),
            )
    defaults = bind_resource_validator(defaults)

    def concrete(stage, binding):
        if "use" not in binding:
            return binding
        try:
            entry = registry.resolve(stage, binding["use"])
        except RegistryError as exc:
            raise ConfigurationError(f"orchestrator.operators.{stage}.use", str(exc)) from None
        return dict(
            {key: value for key, value in binding.items() if key != "use"},
            module=entry.module,
            name=entry.implementation,
        )

    for stage in ("diagnose", "optimize"):
        original = defaults.get(stage, {})
        supplied = remaining.pop(stage, {})
        if not original and not supplied:
            continue
        original, supplied = concrete(stage, original), concrete(stage, supplied)
        has_selector = supplied.keys() & {"module", "name"}
        same_implementation = all(original.get(key) == supplied.get(key) for key in ("module", "name"))
        defaults[stage] = supplied if has_selector and not same_implementation else merge_fn(original, supplied)
    return merge_fn(defaults, remaining, ("orchestrator", "operators"))


def _reconcile_component_operators(
    operators,
    *,
    policy,
    declarations,
    compiled,
    instruction_file,
    skill_profile,
    expanded,
    attach_resource_validator,
    require_resource_guard: bool = True,
):
    expected_ops = attach_resource_validator(bindings(policy, declarations))
    for stage in ("diagnose", "optimize"):
        supplied = operators.get(stage)
        exp_stage = expected_ops.get(stage)
        if not isinstance(supplied, dict) or not isinstance(exp_stage, dict):
            continue
        matches_expected = (
            (supplied.get("module"), supplied.get("name")) == (exp_stage.get("module"), exp_stage.get("name"))
            or supplied.get("use") == exp_stage.get("use")
            or set(_operator_evolution_bindings(supplied, stage=stage)) >= {"policy", "declarations"}
        )
        if not matches_expected:
            continue
        cfg = supplied.setdefault("config", {})
        exp_cfg = exp_stage.get("config", {})
        if "policy" in exp_cfg or "declarations" in exp_cfg:
            _apply_component_strategy_config(stage, supplied, policy, declarations)
        if "resource_validator" in exp_cfg:
            if "resource_validator" not in cfg:
                cfg["resource_validator"] = exp_cfg["resource_validator"]
            elif cfg["resource_validator"] != exp_cfg["resource_validator"]:
                raise ConfigurationError(
                    f"orchestrator.operators.{stage}.config.resource_validator",
                    "Conflicts with the selected Harness",
                )
        for key in ("edit_budget", "max_evidence_chars", "objective"):
            if key in exp_cfg:
                if key not in cfg:
                    cfg[key] = exp_cfg[key]
                elif cfg[key] != exp_cfg[key]:
                    raise ConfigurationError(
                        f"orchestrator.operators.{stage}.config.{key}", "Conflicts with orchestrator"
                    )
    visible = ScopeGuard(ScopeSpec(compiled["editable"], compiled["readonly"], compiled["no_access"]))
    filter_binding = operators.get("filter")
    if isinstance(filter_binding, dict) and (
        filter_binding.get("use") == "resource_guard"
        or (filter_binding.get("module"), filter_binding.get("name"))
        == ("corsi.orchestration.operator.filter.resource_guard", "ResourceGuard")
    ):
        fcfg = filter_binding.setdefault("config", {})
        if "required_entries" not in fcfg:
            fcfg["required_entries"] = _default_required_entries(
                visible,
                instruction_file=instruction_file,
                declarations=declarations,
                skill_profile=skill_profile,
            )
        elif isinstance(fcfg["required_entries"], dict):
            _validate_required_entries(fcfg["required_entries"], visible)
    elif expanded and not skill_profile and require_resource_guard:
        raise ValueError("Executable resource evolution requires ResourceGuard composition")


def bindings(config, declarations=None):
    operator_policy = {key: deepcopy(config[key]) for key in config if key != "no_access"}
    if config["strategy"] == "component_rca":
        args = dict(policy=operator_policy, declarations=rules(declarations))
        return dict(
            diagnose=dict(
                module="corsi.orchestration.operator.diagnose.component_rca",
                name="ComponentDiagnose",
                config=args,
            ),
            optimize=dict(
                module="corsi.orchestration.operator.optimize.component_rca",
                name="ComponentOptimize",
                config=deepcopy(args),
            ),
        )
    args = {
        key: value
        for key, value in operator_policy.items()
        if key not in ("strategy", "editable", "readonly", "modules")
    }
    return dict(
        diagnose=dict(use="raw_passthrough"),
        optimize=dict(module=OPTIMIZE_RESOURCE, name="BoundedPatchOptimize", config=args),
    )


def ahe_path_allowed(profile, path):
    runtime = _target_runtime(profile)
    return path.startswith(("prompts/", "skills/")) or bool(runtime.get("trusted_model_gateway"))


def _expand_entries(entries, declarations):
    return [path for entry in entries for path in (declarations[entry] if entry in declarations else [entry])]


def _available_files(backend, resource_profile, staged_files=None):
    if staged_files is not None:
        return list(staged_files)
    if not backend:
        return None
    from corsi.harness.registry import harness, resolve

    selected = harness(backend)
    if not selected.resource_inventory:
        return None
    return list(resolve(selected.resource_inventory)(resource_profile))


def _resolve_readonly_specificity(
    editable_patterns,
    readonly_patterns,
    *,
    backend=None,
    resource_profile="text",
    staged_files=None,
):
    if not editable_patterns or not readonly_patterns:
        return list(readonly_patterns)
    overlaps = [
        ro
        for ro in readonly_patterns
        if any(_covers(ro, ed) and ro != ed for ed in editable_patterns)
    ]
    if not overlaps:
        return list(readonly_patterns)
    files = _available_files(backend, resource_profile, staged_files=staged_files)
    if files is None:
        return list(readonly_patterns)
    ed_guard = ScopeGuard(ScopeSpec(editable_patterns))
    resolved = []
    for ro in readonly_patterns:
        if ro not in overlaps:
            resolved.append(ro)
            continue
        ro_guard = ScopeGuard(ScopeSpec([ro]))
        for path in sorted(files):
            if ro_guard.resolve(path) == "editable" and ed_guard.resolve(path) != "editable":
                if path not in resolved:
                    resolved.append(path)
    return resolved


def compile_policy(
    profile,
    no_access,
    declarations=None,
    *,
    instruction_file=None,
    evolution_paths=None,
    backend=None,
    method_operators=None,
    warnings=None,
    staged_files=None,
):
    from corsi.application.recipe.loader import infer_strategy

    scope_cfg = profile.get("scope")
    orchestrator = profile.get("orchestrator") or {}
    operators = deepcopy(orchestrator.get("operators", {}))
    skill_profile = False
    if evolution_paths is not None:
        if backend == "jiuwenswarm":
            from corsi.harness.jiuwenswarm import SKILL_PROFILE, resource_components, validate_components

            selected_profile = _target_resources(profile)
            skill_profile = selected_profile == SKILL_PROFILE
            trusted = validate_components(declarations or resource_components(selected_profile), selected_profile)
            evolution_paths = None if skill_profile else tuple(p for values in trusted.values() for p in values)
            if not skill_profile:
                no_access = list(dict.fromkeys([*no_access, "agent.yaml"]))
        else:
            trusted = rules({"prompt": list(evolution_paths)})
        if declarations is not None and rules(declarations) != trusted:
            raise ValueError("Harness components must match its trusted prompt-only declaration")
        declarations = trusted

    def scope(editable, readonly, fixed):
        if skill_profile or (backend and backend.endswith("-source")):
            fixed = list(dict.fromkeys([*no_access, *fixed]))
        if evolution_paths is not None:
            if (readonly and not skill_profile) or any(path not in evolution_paths for path in [*editable, *readonly]):
                raise ValueError("Harness permits only its trusted prompt paths and no readonly resources")
            fixed = list(dict.fromkeys([*no_access, *fixed]))
        return dict(editable=editable, readonly=readonly, no_access=fixed)

    def attach_resource_validator(bound):
        if orchestrator.get("use") == "evaluation":
            return bound
        from corsi.harness.registry import harness

        registered = harness(backend) if backend else None
        optimize = bound.get("optimize", {})
        if (
            registered is not None
            and registered.resource_validator
            and optimize.get("name") in ("ComponentOptimize", "BoundedPatchOptimize")
        ):
            optimize.setdefault("config", {})["resource_validator"] = registered.resource_validator
        return bound

    if scope_cfg is None:
        if skill_profile:
            return scope(
                [p for values in declarations.values() for p in values], [], list(no_access)
            ), attach_resource_validator(operators)
        if evolution_paths is not None:
            return scope(list(evolution_paths), [], list(no_access)), attach_resource_validator(operators)
        declarations = rules(declarations)
        from corsi.harness.components import component_for

        instruction = instruction_file or "prompts/system.md"
        declared = component_for(instruction, declarations) is not None
        if not declared and profile["loop"]["max_attempts"]:
            raise ValueError(f"Default Prompt is outside the declared resources: {instruction}")
        editable = [instruction] if declared else []
        return dict(editable=editable, readonly=declarations.get("skill", []), no_access=list(no_access)), operators

    strategy = infer_strategy(orchestrator)
    is_external = bool(orchestrator.get("module"))
    declared_stages: set[str] | None = None
    if is_external:
        from corsi.orchestration.assembly import operator_slots

        configurable, fixed = operator_slots(orchestrator)
        declared_stages = set(configurable) | set(fixed)
        strategy = (
            "component_rca"
            if ("diagnose" in declared_stages or "optimize" in declared_stages)
            else "bounded_patch"
        )
    elif strategy is None:
        strategy = "component_rca" if "diagnose" in operators or "optimize" in operators else "bounded_patch"
    declarations = rules(declarations)
    policy = normalize_scope(scope_cfg, strategy=strategy, declarations=declarations, orchestrator=orchestrator)
    from corsi.application.native_methods import METHODS, harness_adaptations, is_liteagent_editor

    compiled, paths, expanded = _resolve_scope(
        profile,
        policy,
        declarations,
        scope,
        instruction_file=instruction_file,
        backend=backend,
        warnings=warnings,
        staged_files=staged_files,
    )

    if not is_external and strategy in METHODS:
        adapted = harness_adaptations(policy, instruction_file=instruction_file, editable_paths=paths)
        standard = {
            "gepa": {"diagnose": "gepa_reflection", "optimize": "gepa_instruction"},
            "ace": {"diagnose": "ace_playbook_reflector", "optimize": "ace_playbook_updater"},
            "ahe": {
                "diagnose": "ahe_debugger",
                "optimize": "ahe_agentic_mutator",
                "filter": "ahe_manifest_filter",
            },
            "opro": {"diagnose": "opro_history", "optimize": "opro_text"},
            "skillopt": {"diagnose": "skillopt_reflection", "optimize": "skillopt_update"},
            "skilladam": {"diagnose": "skilladam_memory", "optimize": "skilladam_proposal"},
            "evo_harness": {"diagnose": "evo_harness_reflection", "optimize": "evo_harness_curator"},
            "evoprompt": {"optimize": "evoprompt_evolver"},
            "dynamic_cheatsheet": {"optimize": "dc_curator"},
            "memevolve": {"diagnose": "memevolve_analyzer", "optimize": "memevolve_generator"},
            "dgm": {"diagnose": "dgm_reflection", "optimize": "direct_llm_patch"},
            "hyperagents": {"diagnose": "hyperagents_meta_reflect", "optimize": "direct_llm_patch"},
            "meta_harness": {"diagnose": "meta_harness_diagnose", "optimize": "direct_llm_patch"},
            "arbor": {"diagnose": "arbor_planner", "optimize": "direct_llm_patch"},
            "adas": {"diagnose": "adas_meta_agent", "optimize": "adas_code_applier"},
            "darwinx": {"diagnose": "darwinx_analyzer", "optimize": "direct_llm_patch"},
            "modular_rsi": {"diagnose": "modular_rsi_diagnoser", "optimize": "modular_rsi_editor"},
            "autosaddler": {"diagnose": "autosaddler_diagnoser", "optimize": "autosaddler_editor"},
            "harness2": {"diagnose": "harness2_proposer", "optimize": "harness2_editor"},
            "wallace": {
                "select": "wallace_wrs_selector",
                "diagnose": "wallace_digester",
                "optimize": "wallace_agent_proposer",
                "filter": "wallace_package_guard",
            },
            "textgrad": {"diagnose": "textgrad_backward", "optimize": "textgrad_updater"},
            "miprov2": {"diagnose": "miprov2_proposer", "optimize": "miprov2_composer"},
        }[strategy]
        from corsi.application.experiment import _merge, _validate_operator_binding
        from corsi.harness.registry import harness
        from corsi.orchestration.registry import builtin_registry

        registry = builtin_registry()

        def uses_standard(stage, binding):
            if stage not in standard:
                return False
            if strategy == "ahe" and stage == "optimize" and is_liteagent_editor(binding):
                return True
            if binding.get("use") == standard[stage]:
                return True
            if "module" not in binding:
                return False
            entry = registry.resolve(stage, standard[stage])
            return (binding.get("module"), binding.get("name")) == (entry.module, entry.implementation)

        if method_operators is None:
            if orchestrator.get("use") != "evaluation":
                _reconcile_method_operators(
                    operators,
                    policy=policy,
                    declarations=declarations,
                    compiled=compiled,
                    backend=backend,
                    adapted=adapted,
                    uses_standard=uses_standard,
                    harness_fn=harness,
                    registry=registry,
                )
            return compiled, operators

        merged = _merge_template_operators(
            method_operators,
            operators,
            method=strategy,
            policy=policy,
            compiled=compiled,
            backend=backend,
            instruction_file=instruction_file,
            adapted=adapted,
            uses_standard=uses_standard,
            is_liteagent_editor=is_liteagent_editor,
            registry=registry,
            harness_fn=harness,
            bind_resource_validator=attach_resource_validator,
            merge_fn=_merge,
            validate_binding_fn=_validate_operator_binding,
        )
        return compiled, merged

    if orchestrator.get("use") != "evaluation" and operators.keys() >= {"diagnose", "optimize"}:
        _reconcile_component_operators(
            operators,
            policy=policy,
            declarations=declarations,
            compiled=compiled,
            instruction_file=instruction_file,
            skill_profile=skill_profile,
            expanded=expanded,
            attach_resource_validator=attach_resource_validator,
            require_resource_guard=(not is_external or "filter" in declared_stages),
        )
        return compiled, operators

    if not is_external:
        operators.update(bindings(policy, declarations))
    visible = ScopeGuard(ScopeSpec(compiled["editable"], compiled["readonly"], compiled["no_access"]))
    filter_binding = operators.get("filter")
    is_resource_guard = isinstance(filter_binding, dict) and (
        filter_binding.get("use") == "resource_guard"
        or (filter_binding.get("module"), filter_binding.get("name"))
        == ("corsi.orchestration.operator.filter.resource_guard", "ResourceGuard")
    )
    if is_resource_guard:
        config = filter_binding.setdefault("config", {})
        if is_external:
            if "required_entries" not in config:
                config["required_entries"] = _default_required_entries(
                    visible,
                    instruction_file=instruction_file,
                    declarations=declarations,
                    skill_profile=skill_profile,
                )
            elif isinstance(config["required_entries"], dict):
                _validate_required_entries(config["required_entries"], visible)
        else:
            config["required_entries"] = _default_required_entries(
                visible,
                instruction_file=instruction_file,
                declarations=declarations,
                skill_profile=skill_profile,
                initial=config.get("required_entries", {}),
            )
    if expanded and not skill_profile:
        needs_guard = not is_external or (declared_stages is not None and "filter" in declared_stages)
        if not is_resource_guard and needs_guard:
            raise ValueError("Executable resource evolution requires ResourceGuard composition")
        if is_resource_guard and not is_external and filter_binding.get("use") == "resource_guard":
            operators["filter"] = dict(
                {key: value for key, value in filter_binding.items() if key != "use"},
                module="corsi.orchestration.operator.filter.resource_guard",
                name="ResourceGuard",
            )
    return compiled, attach_resource_validator(operators)
