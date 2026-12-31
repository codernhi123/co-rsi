# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prepare harness resources and one Recipe; production never goes through smoke."""

import os
from copy import deepcopy
from pathlib import Path

import yaml

from corsi.adapters.benchmark.binding import (
    dataset_provider,
    experiment_binding,
    experiment_entry,
    experiment_name,
    resolve_type,
    verify_dataset_inputs,
)
from corsi.adapters.worker.jiuwenswarm.worker import jiuwen_worker_execution
from corsi.harness.components import backend_rules
from corsi.harness.registry import component, harness, load_managed_environment, resolve, task_harness
from corsi.harness.worker_options import ahe_edit_budgets
from corsi.harness.worker_options import configure_recipe_editor as configure_recipe_editor
from corsi.kernel.recipe import bind_scoped_filter as bind_scoped_filter
from corsi.kernel.recipe import bind_target_scoped_filter as bind_target_scoped_filter

ACE_REFLECTION_GRADER = ("corsi.algorithm.ace.reflection_grading", "ACEReflectionBenchmark")


def bind_host_environments(config, *, operation):
    """Resolve registered defaults once for new preparations, leaving explicit role paths intact."""
    target = config["target"]
    roles = [target]
    if operation != "evaluate" and config["loop"]["max_attempts"] and config.get("worker"):
        worker_meta = effective_worker(
            target["backend"],
            config["worker"],
            operators=(config.get("orchestrator") or {}).get("operators"),
        )
        if worker_meta["client"] != "corsi.substrate.metering.model_client:AgentCoreClient":
            roles.append(config["worker"])
    for role in roles:
        runtime = role.get("runtime", role)
        if role.get("environment") or runtime.get("container_image") or runtime.get("gateway_url"):
            continue
        backend = role.get("backend", target["backend"])
        if role is not target and backend == target["backend"]:
            continue
        selected = (
            experiment_harness(backend, config["evaluation"]["benchmark"]) if role is target else harness(backend)
        )
        if not selected.external or not selected.environment_default:
            continue
        directory = resolve(selected.environment_default)()
        if directory:
            role["environment"] = directory


def host_paths(backend, environment, *, cancelled=None):
    """Use the same runtime binding for recipe planning and materialization."""
    selected = harness(backend)
    if selected.host_runtime:
        native = resolve(selected.host_runtime)(environment)
        if native is not None:
            return native
    if cancelled is None:
        managed = load_managed_environment(backend, environment)
    else:
        managed = resolve(selected.environment_check)(environment, cancelled=cancelled)
        if managed["backend"] != backend:
            raise ValueError("Backend differs from managed environment")
    return dict(
        source_dir=managed["source_dir"],
        python_executable=managed["python_executable"],
        environment=str(Path(environment).resolve()),
    )


def experiment_harness(backend, benchmark):
    selected = harness(backend)
    if not selected.sandbox_options_factory or not isinstance(benchmark, dict):
        return selected
    entry = experiment_entry(benchmark)
    kind = entry.task_kind if entry else None
    if kind is None:
        kind = getattr(resolve_type(experiment_binding(benchmark)), "task_kind", None)
    return task_harness(backend, kind)


def _runtime(backend, source_dir, python_executable, environment, cancelled, *, container_only=False, selected=None):
    selected = selected or harness(backend)
    if container_only and selected.external:
        return selected, {}
    if environment is not None:
        if source_dir is not None or python_executable is not None or not selected.external:
            raise ValueError("Use one registered managed environment, not source/path overrides")
        return selected, host_paths(backend, environment, cancelled=cancelled)
    if selected.external:
        if source_dir is None or python_executable is None:
            raise ValueError("External harness requires fixed source and independent interpreter")
        native = dict(
            source_dir=str(Path(source_dir).resolve()),
            python_executable=os.path.abspath(python_executable),
        )
    else:
        if source_dir is not None or python_executable is not None:
            raise ValueError("Bundled harness uses its registered resources and current interpreter")
        native = {}
    return selected, native


def effective_worker(backend, options=None, *, operators=None):
    """Resolve the actual Worker independently from the Task's native runtime."""
    options = options or {}
    if "type" in options:
        raise ValueError(
            "worker.type refers to the retired FlashRSI Worker; select a Harness with worker.backend"
        )
    from corsi.application.native_methods import is_liteagent_editor, is_wallace_proposer

    optimize = (operators or {}).get("optimize", {})
    builtin = is_liteagent_editor(optimize)
    name = options.get("backend", "liteagent" if builtin else backend)
    if is_wallace_proposer(optimize):
        return dict(
            backend=name,
            client="corsi.substrate.metering.model_client:AgentCoreClient",
            options={},
            builtin_editor=False,
        )
    budgets = ahe_edit_budgets(dict(options, backend=name)) if builtin else {}
    return dict(
        backend=name,
        client="corsi.adapters.worker.client:AgentClient",
        options=budgets,
        builtin_editor=builtin,
    )


def container_only_target(config, worker=None, *, has_transfer=False):
    target = config["target"]
    backend = target["backend"]
    runtime = target.get("runtime") or {}
    if not harness(backend).external or not runtime.get("container_image") or has_transfer:
        return False
    orchestrator = config["orchestrator"]
    if orchestrator.get("use") == "evaluation":
        return True
    if worker is None:
        worker = worker_selection(target, orchestrator["operators"], worker=config.get("worker"))
    return bool(worker.get("container_image") or worker.get("environment") or worker["backend"] != backend)


def legacy_container_environment(target):
    """Legacy Broker container environments are retired in favor of zero-image ACP."""
    del target
    return False


def worker_image(target, backend, *, worker=None):
    """Select an explicitly configured Worker image; default is zero-image host execution."""
    del target, backend
    options = worker or {}
    if options.get("execution") == "process":
        if options.get("container_image"):
            raise ValueError("Process Worker cannot use a container image")
        return None
    return options.get("container_image")


def worker_selection(target, operators, *, worker=None):
    options = dict(worker or {})
    selection = effective_worker(target["backend"], options, operators=operators)
    if selection["client"] == "corsi.substrate.metering.model_client:AgentCoreClient":
        if options.get("execution") not in (None, "process"):
            raise ValueError("Metered model Worker supports only process execution")
        if options.get("container_image"):
            raise ValueError("Process Worker cannot use a container image")
        options.update(selection["options"], backend=selection["backend"], execution="process")
        options.pop("container_image", None)
        return options
    options.update(selection["options"], backend=selection["backend"])
    image = worker_image(target, selection["backend"], worker=worker)
    if options.get("execution") not in (None, "acp", "process", "container"):
        raise ValueError("Worker execution must be acp or process")
    if selection["backend"] == "jiuwenswarm":
        local = not image and options.get("environment") is not None
        options["execution"] = jiuwen_worker_execution(options.get("execution"), local=local)
    if options.get("execution") == "container" and not image:
        raise ValueError("Container Worker requires a container image")
    if image is not None:
        options["container_image"] = image
    else:
        options.pop("container_image", None)
    return options


_AGENT_CORE_MODEL_KEYS = frozenset(
    {
        "client_provider",
        "api_key_env",
        "api_base_env",
        "base_url_env",
        "api_base",
        "model_env",
        "model",
        "timeout",
        "max_tokens",
        "temperature",
        "reasoning_effort",
        "reasoning",
        "context_window",
    }
)


def _agent_core_client_config(options, *, allow_models=False):
    if not isinstance(options, dict):
        raise ValueError("Worker model configuration must be a mapping")
    allowed = _AGENT_CORE_MODEL_KEYS | ({"models", "execution"} if allow_models else set())
    unknown = sorted(set(options) - allowed, key=str)
    if unknown:
        raise ValueError(f"Unsupported AgentCoreClient worker fields: {', '.join(unknown)}")
    if allow_models and options.get("execution") not in (None, "process"):
        raise ValueError("Metered model Worker supports only process execution")
    if options.get("model") is not None and options.get("model_env") is not None:
        raise ValueError("Specify at most one of model or model_env")
    if sum(options.get(key) is not None for key in ("api_base", "base_url_env", "api_base_env")) > 1:
        raise ValueError("Specify at most one of api_base, base_url_env, or api_base_env")
    if options.get("reasoning") is not None and options.get("reasoning_effort") is not None:
        raise ValueError("Specify at most one of reasoning or reasoning_effort")
    if options.get("api_base_env") is not None:
        api_base_env = options["api_base_env"]
    elif options.get("base_url_env") is not None:
        api_base_env = options["base_url_env"]
    else:
        api_base_env = "OPENAI_BASE_URL"
    client_config = dict(
        client_provider=options.get("client_provider", "OpenAI"),
        api_key_env=options.get("api_key_env", "OPENAI_API_KEY"),
        api_base_env=api_base_env,
        model_env=options.get("model_env", "WORKER_MODEL_NAME"),
        timeout=options.get("timeout", 600),
        max_tokens=options.get("max_tokens"),
    )
    if options.get("model") is not None:
        client_config.pop("model_env", None)
        client_config["model"] = options["model"]
    if options.get("api_base") is not None:
        client_config.pop("api_base_env", None)
        client_config["api_base"] = options["api_base"]
    if options.get("temperature") is not None:
        client_config["temperature"] = options["temperature"]
    if options.get("reasoning_effort") is not None:
        client_config["reasoning"] = dict(effort=options["reasoning_effort"])
    elif options.get("reasoning") is not None:
        client_config["reasoning"] = options["reasoning"]
    if options.get("context_window") is not None:
        client_config["context_window"] = options["context_window"]
    return client_config


def _worker_named_models(options):
    declared = options.get("models")
    if declared is None:
        return {}
    if not isinstance(declared, dict) or not declared:
        raise ValueError("worker.models must be a nonempty mapping of named models")
    for name in declared:
        if (
            not isinstance(name, str)
            or not name
            or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789_-" for c in name)
        ):
            raise ValueError("worker.models names must use lowercase letters, digits, - and _")
    result = {}
    for name, entry in sorted(declared.items()):
        if not isinstance(entry, dict):
            raise ValueError(f"worker.models.{name} must be a mapping")
        result[name] = _agent_core_client_config(entry)
    return result


def worker_configuration(backend, native, options, *, cancelled=None, operators=None):
    options = dict(options)
    execution = options.pop("execution", None)
    worker = effective_worker(backend, options, operators=operators)
    if worker["client"] == "corsi.substrate.metering.model_client:AgentCoreClient":
        if execution not in (None, "process"):
            raise ValueError("Metered model Worker supports only process execution")
        options.pop("backend", None)
        options.pop("operations", None)
        return worker, _agent_core_client_config(options, allow_models=True)
    actual_backend = worker["backend"]
    if actual_backend == "jiuwenswarm":
        execution = jiuwen_worker_execution(
            execution,
            local=not options.get("container_image") and options.get("environment") is not None,
        )
        options["worker_execution"] = execution
        # Local ACP workers use the same pinned interpreter as process workers.
        host_bound = options.get("environment") or (actual_backend == backend and native.get("python_executable"))
        custom_runtime = options.get("gateway_url") or options.get("acp_command")
        if execution == "acp" and (not host_bound or custom_runtime):
            return worker, dict(options, backend=actual_backend, **worker["options"])
    if "container_image" in options and options["container_image"] is None:
        options = {key: value for key, value in options.items() if key != "container_image"}
    config = dict(options)
    config.update(worker["options"], backend=worker["backend"])
    if options.get("container_image"):
        return worker, config
    if "backend" in options or "environment" in options:
        name = config.pop("backend")
        environment = config.pop("environment", None)
        selected = harness(name)
        if selected.worker is None:
            raise ValueError(f"Harness {name} does not provide a Worker")
        if name == backend and environment is None:
            worker_native = native
        elif environment is not None and cancelled is None:
            worker_native = host_paths(name, environment)
        else:
            _, worker_native = _runtime(name, None, None, environment, cancelled)
        return dict(worker, backend=name), dict(config, backend=name, **worker_native)
    worker_native = native if worker["backend"] == backend else {}
    return worker, dict(config, **worker_native)


def target_configuration(backend, native, options, *, selected=None):
    selected = selected or harness(backend)
    if selected.target_options:
        return resolve(selected.target_options)(options)
    if selected.direct_target:
        return dict(options)
    return dict(options, backend=backend, **native)


def normalize_target(backend, native, options, base_dir, *, selected=None):
    from corsi.harness.harness_options import normalize_native_target

    selected = selected or harness(backend)
    config = target_configuration(backend, native, options, selected=selected)
    if selected.direct_target:
        return resolve(selected.normalize)(config, base_dir=base_dir)
    return normalize_native_target(config, base_dir)


def effective_resource_profile(target, scope=None):
    """Resolve preparation resources without adding a redundant user option."""
    if "resources" in target:
        return target["resources"]
    if target.get("backend") == "jiuwenswarm-source":
        from corsi.harness.jiuwenswarm.source import experiment_resource_profile

        if scope is not None:
            return experiment_resource_profile(scope)
        runtime = target.get("runtime")
        return runtime.get("source_resources", "text") if isinstance(runtime, dict) else "text"
    return "text"


def validate_evolution_profile(target, worker, scope, *, strategy=None, operators=None):
    selected = harness(target["backend"])
    resource_profile = effective_resource_profile(target, scope)
    if resource_profile not in selected.evolution_profiles:
        raise ValueError("Harness resource profile is not enabled for evolution")
    worker = worker or {}
    if "type" in worker:
        effective_worker(target["backend"], worker, operators=operators)
    worker_meta = effective_worker(target["backend"], worker, operators=operators)
    if worker_meta["client"] != "corsi.substrate.metering.model_client:AgentCoreClient":
        worker_backend = worker_meta["backend"]
        if not harness(worker_backend).worker:
            raise ValueError(f"Harness {worker_backend} does not provide a Worker; select worker.backend")
        acp_or_container_worker = harness(worker_backend).transport == "acp" or bool(
            worker.get("container_image") and harness(worker_backend).worker
        )
        if worker_backend == "jiuwenswarm":
            acp_or_container_worker = jiuwen_worker_execution(
                worker.get("execution"), local=worker.get("environment") is not None
            ) in ("acp", "process")
        if not acp_or_container_worker and worker.get("max_turns") != 1:
            raise ValueError("Resource evolution uses a one-turn text Worker")
    if target["backend"] == "jiuwenswarm-source" and strategy == "ahe":
        from corsi.harness.components import _covers
        from corsi.harness.jiuwenswarm.source import TREE_LAYOUT, subtree_exclusions, subtree_layout

        identity = source_layout_identity(target.get("runtime") or {})
        layout = subtree_layout(identity)
        if layout is not None or identity.get("source_layout") == TREE_LAYOUT:
            excluded = subtree_exclusions() if layout is None else layout["exclude"]
            paths = (path for entries in (scope or {}).get("modules", {}).values() for path in entries)
            if any(any(_covers(rule, path) for rule in excluded) for path in paths):
                raise ValueError("AHE modules exceed the JiuwenSwarm subtree layout")
    if target["backend"] == "jiuwenswarm" and strategy == "ahe" and operators is not None:
        if not effective_worker(target["backend"], worker, operators=operators)["builtin_editor"]:
            raise ValueError("JiuwenSwarm AHE requires the built-in LiteAgent editor")


def _recipe(backend, selected, native, profile, grading, *, cancelled=None, staged_files=None):
    from corsi.application.evolution import compile_policy
    from corsi.application.recipe.loader import infer_strategy

    evaluation_only = profile["orchestrator"].get("use") == "evaluation"
    scope_profile = dict(profile, scope=None) if evaluation_only else dict(profile)
    scope_profile["target"] = dict(
        profile.get("target") or {},
        runtime=profile["runtime"],
        resources=profile.get("resources", "text"),
    )
    scope, operators = compile_policy(
        scope_profile,
        selected.no_access,
        resource_declaration(
            selected,
            profile.get("components"),
            profile=profile.get("resources", "text"),
            runtime=profile["runtime"],
        ),
        instruction_file=selected.instruction_file,
        evolution_paths=selected.evolution_paths,
        backend=backend,
        staged_files=staged_files,
    )
    bind_scoped_filter(operators, backend)
    if infer_strategy(profile["orchestrator"]) == "ace" and profile["loop"]["max_attempts"]:
        grading = deepcopy(grading)
        grading["benchmark"] = dict(
            module=ACE_REFLECTION_GRADER[0],
            name=ACE_REFLECTION_GRADER[1],
            config=dict(benchmark=grading["benchmark"]),
        )
    recipe_worker = None
    if not evaluation_only:
        worker, worker_options = worker_configuration(
            backend, native, profile["worker"], cancelled=cancelled, operators=operators
        )
        recipe_worker = dict(
            client=component(worker["client"], worker_options),
            provider="openai-compatible",
            model_name=(
                worker_options.get("model") or "environment-selected-agent"
                if worker["client"] == "corsi.substrate.metering.model_client:AgentCoreClient"
                else "environment-selected-agent"
            ),
        )
        named_models = _worker_named_models(profile["worker"])
        if named_models:
            if worker["client"] != "corsi.substrate.metering.model_client:AgentCoreClient":
                raise ValueError("worker.models requires a metered model Worker")
            recipe_worker["models"] = {
                name: dict(
                    client=component(worker["client"], cfg),
                    provider="openai-compatible",
                    model_name=cfg.get("model") or "environment-selected-agent",
                )
                for name, cfg in named_models.items()
            }
    raw_orchestrator = profile.get("orchestrator", dict(use="default", config={}))
    result = dict(
        name="agent-harness-" + backend,
        target=dict(
            source="source",
            include=["**"],
            exclude=[],
            adapter=component(
                selected.target, target_configuration(backend, native, profile["runtime"], selected=selected)
            ),
        ),
        worker=recipe_worker,
        scope=scope,
        orchestrator=dict(raw_orchestrator, operators=operators),
        loop=deepcopy(profile["loop"]),
        evaluation=dict(deepcopy(profile["evaluation"]), **grading),
    )
    if profile.get("pythonpath"):
        result["pythonpath"] = list(profile["pythonpath"])
    return result


def source_layout_identity(runtime):
    return runtime.get("source_build_identity") or (
        {"source_layout": runtime["source_layout"]} if "source_layout" in runtime else {}
    )


def collect_seed_overlay(seed_dir, selected, *, profile="text", runtime=None):
    """Validate and read experiment-level initial prompt/skill files before staging."""
    from io import StringIO

    from corsi.contracts.models import ScopeSpec, validate_relative_path
    from corsi.harness.components import component_for, skill_description
    from corsi.substrate.storage.scope_guard import ScopeGuard

    if selected.seed_sync is None:
        raise ValueError(f"Harness {selected.resource_key or 'backend'!r} does not support target.seed overlays")
    root = Path(seed_dir)
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"target.seed must be an existing directory: {seed_dir}")
    resolved_root = root.resolve(strict=True)
    protected = ScopeGuard(ScopeSpec(["**"], [], list(selected.no_access)))
    upper = resource_declaration(selected, profile=profile, runtime=runtime)
    files = {}
    for entry in sorted(root.rglob("*")):
        relative = entry.relative_to(root)
        if "__pycache__" in relative.parts or entry.suffix in (".pyc", ".pyo"):
            continue
        if entry.is_symlink() or getattr(entry, "is_junction", lambda: False)():
            raise ValueError(f"Seed resource links are unsupported: {relative.as_posix()}")
        if entry.is_dir():
            continue
        if not entry.is_file():
            raise ValueError(f"Seed resource must be a regular file: {relative.as_posix()}")
        rel = relative.as_posix()
        validate_relative_path(rel)
        if not entry.resolve(strict=True).is_relative_to(resolved_root):
            raise ValueError(f"Seed resource escapes its root: {rel}")
        if protected.resolve(rel) in ("no_access", "hidden"):
            raise ValueError(f"Seed resource cannot override protected path: {rel}")
        category = component_for(rel, upper)
        if category not in ("prompt", "skill"):
            raise ValueError(
                f"Seed resource {rel!r} must belong to prompt or skill components (got {category!r})"
            )
        payload = entry.read_bytes()
        parts = rel.split("/")
        if len(parts) == 3 and parts[0] == "skills" and parts[2] == "SKILL.md":
            try:
                text = payload.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError(f"Seed Skill must be valid UTF-8: {rel}") from exc
            skill_description(StringIO(text), parts[1])
        files[rel] = payload
    if not files:
        raise ValueError("target.seed directory contains no resource files")
    return files


def apply_seed_overlay(
    source_dir,
    seed_dir,
    selected,
    *,
    backend,
    profile="text",
    runtime=None,
    expected_checksums=None,
):
    """Overlay validated experiment seed files onto a materialized backend source tree."""
    del backend
    from corsi.adapters.benchmark.pinned_data import digest

    root = Path(source_dir)
    files = collect_seed_overlay(seed_dir, selected, profile=profile, runtime=runtime)
    if expected_checksums is not None:
        actual_checksums = {rel: digest(content) for rel, content in sorted(files.items())}
        if actual_checksums != expected_checksums:
            raise ValueError("target.seed files changed after planning")
    for rel, content in sorted(files.items()):
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    resolve(selected.seed_sync)(root)
    return sorted(files)


def resource_declaration(selected, explicit=None, *, profile="text", runtime=None):
    if profile not in selected.resource_profiles:
        raise ValueError(f"Unknown {selected.resource_key or 'harness'} resource profile: {profile!r}")
    if selected.resource_key == "liteagent" and profile in ("text", "resources"):
        from corsi.harness.liteagent import resource_components, validate_components

        return validate_components(
            explicit if explicit is not None else resource_components(profile),
            profile,
        )
    runtime_options = runtime if runtime is not None else {}
    if selected.resource_key == "jiuwenswarm" and selected.artifact_mounts:
        identity = source_layout_identity(runtime_options)
        if "source_layout" in identity:
            from corsi.harness.components import _covers, rules
            from corsi.harness.jiuwenswarm.source import resource_components

            upper = resource_components(profile, source_identity=identity)
            declaration = upper if explicit is None else rules(explicit)
            for kind, paths in declaration.items():
                for path in paths:
                    if not any(_covers(bound, path) for bound in upper.get(kind, ())):
                        raise ValueError(f"Resource {kind}: {path} exceeds the JiuwenSwarm layout")
            return declaration
    if selected.resource_key == "jiuwenswarm" and selected.resource_categories:
        from corsi.harness.jiuwenswarm import resource_components, validate_components

        explicit = validate_components(explicit if explicit is not None else resource_components(profile), profile)
    return backend_rules(selected, explicit)


def _freeze_declaration(source, selected, explicit=None, *, profile="text", runtime=None):
    declaration = resource_declaration(selected, explicit, profile=profile, runtime=runtime)
    path = source / "components.yaml"
    from corsi.harness.components import read_yaml

    if explicit is not None or not path.is_file() or read_yaml(path.read_bytes()) != declaration:
        path.write_text(yaml.safe_dump(declaration, sort_keys=True), encoding="utf-8")


def prepare_profile(
    destination,
    *,
    backend,
    source_dir,
    python_executable,
    environment,
    dataset_cache,
    offline,
    cancelled,
    profile,
    container_only=False,
):
    benchmark = profile["benchmark"]
    plan = profile["dataset_plan"]
    verify_dataset_inputs(plan)
    selected, native = _runtime(
        backend, source_dir, python_executable, environment, cancelled,
        container_only=container_only, selected=experiment_harness(backend, benchmark),
    )
    root = Path(destination).resolve()
    root.mkdir(parents=True, exist_ok=False)
    if plan is not None:
        materialize = getattr(dataset_provider(benchmark), "materialize_dataset", None)
        if callable(materialize):
            name = plan["data"].get("benchmark", experiment_name(benchmark))
            cache = dataset_cache or Path.home() / ".cache/corsi" / name
            materialize(
                deepcopy(plan),
                dict(
                    root=root,
                    cache=Path(cache),
                    offline=offline,
                    cancelled=cancelled,
                ),
            )
    resource_profile = profile.get("resources", "text")
    resource_options = {"profile": resource_profile} if backend == "jiuwenswarm" or resource_profile != "text" else {}
    resource_options.update(
        {key: profile["runtime"][key] for key in selected.resource_target_options if key in profile["runtime"]}
    )
    source = resolve(selected.resources)(root / "source", **resource_options)
    if profile.get("seed"):
        apply_seed_overlay(
            source,
            profile["seed"],
            selected,
            backend=backend,
            profile=resource_profile,
            runtime=profile["runtime"],
            expected_checksums=profile.get("seed_checksums"),
        )
    _freeze_declaration(
        source,
        selected,
        profile.get("components"),
        profile=profile.get("resources", "text"),
        runtime=profile["runtime"],
    )
    from corsi.application.recipe.loader import infer_strategy

    instruction = selected.instruction_file
    if profile["loop"]["max_attempts"] and infer_strategy(profile["orchestrator"]) in (
        "gepa",
        "ace",
        "opro",
    ):
        if not instruction or not (source / instruction).is_file():
            raise ValueError("Target instruction_file is missing from prepared resources")
        if not (source / instruction).read_text(encoding="utf-8").strip():
            raise ValueError("Target instruction_file must be nonempty UTF-8 text")
        if backend == "liteagent":
            from corsi.harness.components import validate_agent

            selections = validate_agent((source / "agent.yaml").read_bytes())
            if selections.get("prompts", {}).get("system", instruction) != instruction:
                raise ValueError("Target instruction_file differs from the selected system prompt")
    prompt = profile.get("system_prompt")
    if prompt is not None and (not selected.preserve_instruction or prompt):
        (source / (instruction or "prompts/system.md")).write_text(prompt + "\n", encoding="utf-8")
    from corsi.harness.components import resource_files

    recipe = _recipe(
        backend,
        selected,
        native,
        profile,
        profile["grading"],
        cancelled=cancelled,
        staged_files=sorted(resource_files(source)),
    )
    path = root / "recipe.yaml"
    path.write_text(yaml.safe_dump(recipe, sort_keys=False), encoding="utf-8")
    return path
