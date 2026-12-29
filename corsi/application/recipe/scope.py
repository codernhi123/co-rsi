# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read and narrow a Task Harness's effective Experiment editing scope."""

from copy import deepcopy
from pathlib import Path

from corsi.application.evolution import ahe_path_allowed, compile_policy
from corsi.application.harness import (
    effective_resource_profile,
    resource_declaration,
    validate_evolution_profile,
    worker_selection,
)
from corsi.application.native_methods import METHOD_FLOWS, METHODS, configure, uses_method_flow
from corsi.application.recipe.loader import infer_strategy
from corsi.contracts.models import ScopeSpec
from corsi.contracts.recipe import orchestrator_display_name
from corsi.harness.components import component_for, read_component_file
from corsi.harness.registry import harness, resolve
from corsi.orchestration.scope_limit import load_scope_limit
from corsi.substrate.storage.scope_guard import ScopeGuard


def _guard(scope):
    return ScopeGuard(ScopeSpec(scope["editable"], scope["readonly"], scope["no_access"]))


def _entries(paths, declarations, modules):
    membership = {}
    for name, members in modules.items():
        for path in members:
            membership.setdefault(path, []).append(name)
    entries = []
    for path in paths:
        category = component_for(path, declarations)
        entries.append(
            dict(
                path=path,
                component=category,
                modules=membership.get(path, [category] if category else []),
            )
        )
    return entries


def _selected_scope(preset, entries, template_scope, *, readonly_limit=()):
    modules = {}
    for entry in entries:
        for name in entry["modules"]:
            modules.setdefault(name, []).append(entry["path"])
    raw_readonly = list(template_scope.get("readonly", []))
    if readonly_limit == []:
        readonly = []
    elif readonly_limit == "any":
        readonly = raw_readonly
    else:
        readonly = [item for item in raw_readonly if item in readonly_limit]
    return dict(
        deepcopy(preset.get("scope", {})),
        modules=modules,
        editable=list(dict.fromkeys(entry["component"] for entry in entries)),
        readonly=readonly,
    )


def _compile(template, selected, declarations):
    backend = template["target"]["backend"]
    from corsi.orchestration.assembly import operator_slots

    template = deepcopy(template)
    flow = template.get("orchestrator") or {}
    method = infer_strategy(flow)
    if (template.get("loop") or {}).get("max_attempts") == 0:
        template["scope"] = None
        template["orchestrator"] = flow = dict(use="evaluation", config={}, operators={})
        method = None
    defaults = (
        configure(template)
        if method in METHOD_FLOWS and (not uses_method_flow(method, flow) or not flow.get("operators"))
        else None
    )
    scope, operators = compile_policy(
        template,
        selected.no_access,
        declarations,
        instruction_file=selected.instruction_file,
        evolution_paths=selected.evolution_paths,
        backend=backend,
        method_operators=defaults,
        warnings=None,
    )
    flow = template["orchestrator"]
    _, fixed = operator_slots(flow)
    effective = {**operators, **fixed}
    from corsi.kernel.recipe import _operator_reference
    from corsi.orchestration.registry import builtin_registry

    registry = builtin_registry()
    for stage, binding in effective.items():
        effective[stage] = _operator_reference(binding, stage, registry)
    return dict(
        scope=scope,
        operators=effective,
        fixed_operator_stages=list(fixed),
        orchestrator_use=orchestrator_display_name(flow),
        orchestrator_config=flow.get("config", {}),
        loop=template["loop"],
    )


def _selected_method(template, selected, declarations, preset_scope, preset, method):
    active_loop = dict(template["loop"], max_attempts=template["loop"].get("max_attempts") or 1)
    active_loop.update(deepcopy(preset.get("loop", {})))
    active = dict(
        template,
        scope=preset_scope,
        loop=active_loop,
        orchestrator=deepcopy(preset.get("orchestrator", {})),
    )
    compiled = _compile(active, selected, declarations)
    if method == "ahe":
        target = template["target"]
        worker = dict(template.get("worker") or {})
        if worker.get("backend", target["backend"]) != "liteagent":
            for key in (
                "execution",
                "environment",
                "container_image",
                "runtime_identity",
                "model_only_network",
                "trusted_model_gateway",
            ):
                worker.pop(key, None)
            worker["model_api"] = harness("liteagent").wire_api
        worker["backend"] = "liteagent"
        worker["operations"] = ["ask", "edit"]
        compiled["worker"] = worker_selection(target, compiled["operators"], worker=worker)
    return compiled


def frozen_evaluation_reason(template):
    """Identify templates dedicated to evaluation independently of the attempt budget."""
    benchmark = (template.get("evaluation") or {}).get("benchmark") or {}
    if benchmark.get("use") == "hello_world":
        return "initial"
    if (template.get("target") or {}).get("resources") == "benchmark-initial":
        return "initial"
    return None


def _method_scope(
    template,
    selected,
    declarations,
    scope,
    rules,
    preset,
    *,
    resource_profile,
    method,
    expand,
    picked,
    frozen_reason,
):
    if frozen_reason:
        raise ValueError("该模板只评估冻结资源")
    limit = load_scope_limit(METHOD_FLOWS[method])
    if limit is None:
        raise ValueError(f"{method} 未声明 scope_limit")
    if limit["editable"] == "any" and not selected.resource_inventory:
        raise ValueError("当前 Harness 未提供初始文件清单，无法逐文件选择")
    target = template["target"]
    validate_evolution_profile(
        target,
        template.get("worker"),
        preset.get("scope"),
        strategy=method,
        operators=(preset.get("orchestrator") or {}).get("operators"),
    )
    template_scope = template.get("scope") or {}
    modules = template_scope.get("modules") or {}
    guard = _guard(scope)
    if limit["editable"] != "any":
        instruction = selected.instruction_file
        if (
            not instruction
            or guard.resolve(instruction) != "editable"
            or component_for(instruction, declarations) != "prompt"
        ):
            raise ValueError("模板未开放 Target 注册的指令文件")
        if expand and selected.resource_inventory:
            if instruction not in resolve(selected.resource_inventory)(resource_profile):
                raise ValueError(f"初始资源缺少 Target 指令文件：{instruction}")
        entries = _entries([instruction], declarations, modules)
        selected_scope = _selected_scope(preset, entries, template_scope, readonly_limit=limit["readonly"])
        compiled = _selected_method(template, selected, declarations, selected_scope, preset, method)
        return dict(available=True, kind="instruction", rules=entries, policy=selected_scope, **compiled)

    if not any(
        entry["component"] and guard.resolve(entry["path"]) == "editable" and ahe_path_allowed(template, entry["path"])
        for entry in rules
    ):
        raise ValueError("模板没有向 AHE 开放可编辑文件规则，配置和代码资源需要可信模型网关")
    if not expand:
        return dict(available=True, kind="files", rules=rules)
    paths = resolve(selected.resource_inventory)(resource_profile)
    editable = sorted(
        {path for path in paths if guard.resolve(path) == "editable" and ahe_path_allowed(template, path)}
    )
    entries = _entries(editable, declarations, modules)
    if not entries:
        raise ValueError("初始资源中没有匹配模板规则的 AHE 可编辑文件")
    available = {entry["path"]: entry for entry in entries}
    chosen = entries
    if picked is not None:
        if not isinstance(picked, list) or not picked or any(not isinstance(path, str) for path in picked):
            raise ValueError("请至少选择一个可编辑文件")
        outside = [path for path in picked if path not in available]
        if outside:
            raise ValueError("文件超出本次 AHE 编辑范围：" + ", ".join(outside))
        chosen = [available.get(path) for path in dict.fromkeys(picked)]
    selected_scope = _selected_scope(preset, chosen, template_scope, readonly_limit=limit["readonly"])
    compiled = _selected_method(template, selected, declarations, selected_scope, preset, method)
    return dict(available=True, kind="files", rules=rules, files=entries, policy=selected_scope, **compiled)


def query_experiment_scope(template, method_policies, *, base_dir=None, method="", expand=False, editable_paths=None):
    """Return compiler-derived rules and method availability for a resolved template."""
    template = deepcopy(template)
    target = template.get("target") or {}
    selected = harness(target.get("backend"))
    scope_cfg = template.get("scope")
    resource_profile = effective_resource_profile(target, scope_cfg)
    if resource_profile not in selected.resource_profiles:
        raise ValueError("Unknown harness resource profile")
    explicit = target.get("components")
    if "components_file" in target:
        if "components" in target or not isinstance(target["components_file"], str):
            raise ValueError("Use components_file OR frozen components mapping")
        declaration = Path(target["components_file"])
        if not declaration.is_absolute():
            if base_dir is None:
                raise ValueError("Relative components_file requires the template directory")
            declaration = Path(base_dir) / declaration
        explicit, _ = read_component_file(declaration)
    declarations = resource_declaration(
        selected, explicit, profile=resource_profile, runtime=target.get("runtime")
    )
    compiled = _compile(template, selected, declarations)
    scope = compiled["scope"]
    modules = (scope_cfg or {}).get("modules") or {}
    rules = _entries(scope["editable"], declarations, modules)
    frozen_reason = frozen_evaluation_reason(template)
    inherited = dict(available=True, kind="template", rules=rules, **compiled)
    expand_inventory = not frozen_reason and expand and not method and selected.resource_inventory
    if frozen_reason:
        inherited.update(kind="frozen", frozen_reason=frozen_reason)
    elif expand_inventory and any("*" in entry["path"] for entry in rules):
        paths = resolve(selected.resource_inventory)(resource_profile)
        guard = _guard(scope)
        inherited["files"] = _entries(
            sorted({path for path in paths if guard.resolve(path) == "editable"}),
            declarations,
            modules,
        )
    if editable_paths is not None and (method != "ahe" or not expand):
        raise ValueError("只有 AHE 支持选择具体编辑文件")
    if method and method not in method_policies:
        raise ValueError("该平台没有所选方法模板")
    methods = {}
    active = inherited
    for name, preset in method_policies.items():
        try:
            preset_strategy = infer_strategy((preset or {}).get("orchestrator")) if isinstance(preset, dict) else None
            if name not in METHODS or not isinstance(preset, dict) or preset_strategy != name:
                raise ValueError("所选方法没有匹配的策略")
            result = _method_scope(
                template,
                selected,
                declarations,
                scope,
                rules,
                preset,
                resource_profile=resource_profile,
                method=name,
                expand=expand and name == method,
                picked=editable_paths if name == method else None,
                frozen_reason=frozen_reason,
            )
        except ValueError as error:
            result = dict(available=False, reason=str(error))
        if name == method:
            active = {**inherited, **result} if frozen_reason else result
        methods[name] = {key: result.get(key) for key in ("available", "reason") if key in result}
    return dict(backend=target["backend"], methods=methods, selection=active)
