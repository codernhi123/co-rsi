# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Canonical Agent Experiment YAML loader, validator, planner, and preparer."""

import hashlib
import json
import os
from copy import deepcopy
from pathlib import Path

import yaml

from corsi.adapters.benchmark.binding import (
    dataset_provider,
    experiment_binding,
    experiment_entry,
    experiment_name,
    resolve_reference,
    resolve_type,
    verify_dataset_inputs,
)
from corsi.contracts.methods import (
    effective_experiment_config as effective_experiment_config,
)
from corsi.contracts.methods import (
    target_reference,
)
from corsi.harness.registry import harness, task_harness
from corsi.substrate.configuration import _merge as _merge
from corsi.substrate.configuration import integer, number

TOP_LEVEL_KEYS = (
    "name",
    "pythonpath",
    "target",
    "worker",
    "scope",
    "orchestrator",
    "loop",
    "evaluation",
    "broker",
    "sandbox",
    "trace_reference",
    "audit_initial_version",
)
TARGET_KEYS = ("kind", "backend", "environment", "resources", "seed", "components", "system_prompt", "runtime")
EPOCH_BATCH_SAMPLER = ("corsi.orchestration.operator.rollout.epoch_batch", "EpochBatchSampler")


class ExperimentError(ValueError):
    pass


class MissingManagedEnvironment(ExperimentError):
    pass


def _config_path(value):
    return Path(os.fspath(value))


def _keys(value, allowed, label):
    if not isinstance(value, dict):
        raise ExperimentError(f"{label}: expected a mapping, got {value!r}")
    unknown = sorted(set(value) - set(allowed), key=str)
    if unknown:
        paths = ", ".join(f"{label}.{key}={value[key]!r}" for key in unknown)
        raise ExperimentError(f"{paths}: expected fields from {', '.join(allowed)}")


def _validate_operator_binding(stage, binding, *, partial=False):
    from corsi.kernel.recipe import validate_operator_binding
    from corsi.substrate.configuration import ConfigurationError

    try:
        validate_operator_binding(binding, partial=partial, stage=stage)
    except ConfigurationError as exc:
        path = ".".join(filter(None, ("orchestrator", "operators", stage, exc.path)))
        raise ExperimentError(f"{path}: {exc.reason}") from None


def _no_secrets(value):
    if isinstance(value, dict):
        if {key.lower() for key in value} & {
            "api_key",
            "base_url",
            "password",
            "authorization",
            "access_token",
            "secret",
        }:
            raise ExperimentError("Use credential environment references, not literal credentials")
        for item in value.values():
            _no_secrets(item)
    elif isinstance(value, list):
        for item in value:
            _no_secrets(item)


def load_experiment(path, *, content=None, pythonpath_override=None):
    """Load an author-owned, complete Agent Experiment from one canonical YAML document."""
    from corsi.application.recipe.composition import _paths, read_document
    from corsi.application.recipe.loader import ConfigLoadError, detect_config_kind

    owner, value, source = read_document(_config_path(path), content=content, limit_kib=256)
    try:
        kind = detect_config_kind(value)
    except ConfigLoadError as exc:
        raise ExperimentError(str(exc)) from exc
    if kind != "agent":
        raise ExperimentError(f"target.kind: expected 'agent', got {kind!r}")
    if isinstance(value, dict) and "schema_version" in value:
        raise ExperimentError(
            "schema_version: schema_version is managed internally by run-format.json "
            "and must be omitted from user configs"
        )
    _keys(value, TOP_LEVEL_KEYS, "experiment")
    _keys(
        value.get("target"),
        (
            "kind",
            "backend",
            "environment",
            "resources",
            "seed",
            "components",
            "components_file",
            "system_prompt",
            "runtime",
        ),
        "target",
    )
    if value.get("scope") is not None:
        _keys(value["scope"], ("editable", "readonly", "no_access", "modules"), "scope")
    if value.get("broker") is not None:
        _keys(value["broker"], ("max_calls", "artifact_stores"), "broker")
    if value.get("sandbox") is not None and not isinstance(value["sandbox"], dict):
        raise ExperimentError(f"sandbox: expected a mapping, got {value['sandbox']!r}")
    if value.get("worker") is not None and not isinstance(value["worker"], dict):
        raise ExperimentError(f"worker: expected a mapping, got {value['worker']!r}")
    try:
        sources = [source]
        value = _paths(value, owner, sources)
        return _validate_config(value, owner, sources, pythonpath_override=pythonpath_override)
    except ExperimentError:
        raise
    except ValueError as exc:
        raise ExperimentError(str(exc)) from exc
    except (KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise ExperimentError(f"Invalid or missing Experiment fields ({type(exc).__name__})") from exc


def _normalize_run_options(value):
    """Validate timing, recovery, scheduling and budget for the loaded Experiment."""
    loop, evaluation = value["loop"], value["evaluation"]
    if "scheduling" in loop:
        from corsi.substrate.configuration import scheduling_options

        loop["scheduling"] = scheduling_options(loop["scheduling"])
    from corsi.application.recipe.composition import _limits

    _limits(value)
    _keys(
        loop.get("budget", {}),
        ("token_limit", "cost_limit", "currency", "cost_basis", "price_file"),
        "budget",
    )
    _keys(evaluation.get("recovery", {}), ("max_retries", "initial_delay", "max_delay"), "recovery")
    for key in ("max_attempts", "max_retries"):
        integer(loop.get(key), "loop." + key, 0)
    integer(loop.get("run_seed"), "loop.run_seed")
    number(loop.get("stage_timeout"), "loop.stage_timeout")
    if loop.get("total_timeout") is not None:
        number(loop["total_timeout"], "loop.total_timeout")
    if loop.get("budget", {}).get("token_limit") is not None:
        integer(loop["budget"]["token_limit"], "budget.token_limit", 0)
    integer(evaluation.get("repetitions"), "evaluation.repetitions", 1)
    for key in ("execution_timeout", "grading_timeout", "total_timeout"):
        if evaluation.get(key) is not None:
            number(evaluation[key], "evaluation." + key)


def _require_active_data_source(benchmark):
    if benchmark.get("source") in ("flashrsi_fixed_v1", "flashrsi_prepared_v1"):
        raise ExperimentError(
            "Historical QA data source retired. Use the original CO-RSI version for the "
            "old experiment, or prepare your own files with evaluation.benchmark.config.source: local."
        )


def _benchmark_config(reference, base_dir):
    entry = experiment_entry(reference)
    config = reference.setdefault("config", {})
    _require_active_data_source(config)
    provider = entry.dataset_provider() if entry is not None else None
    validate_sampling = getattr(provider, "validate_sampling", None)
    validate_at = getattr(provider, "validate_sampling_at", None)
    sampling = (
        validate_at(config, base_dir=base_dir) if validate_at else validate_sampling and validate_sampling(config)
    )
    if not sampling:
        binding = resolve_reference(reference)
        definition = resolve_type(binding)
        normalized = definition.resolve_config(binding["config"], base_dir=base_dir)
        if entry is not None and "source" in config:
            normalized["source"] = config["source"]
        reference["config"] = config = normalized
    return entry, config


def _validate_epoch_batch_rollout(value, counts):
    flow = value.get("orchestrator", {})
    operators = flow.get("operators") or {}
    rollout = operators.get("rollout")
    if not isinstance(rollout, dict):
        return
    if (rollout.get("module"), rollout.get("name")) != EPOCH_BATCH_SAMPLER:
        return
    from corsi.adapters.benchmark.pinned_data import full_pool

    if full_pool(counts):
        raise ExperimentError("Epoch scheduling requires explicit sample counts")
    config = rollout.get("config") or {}
    _keys(config, ("batch_size", "num_epochs", "seed"), "orchestrator.operators.rollout.config")
    for key in ("num_epochs", "batch_size"):
        integer(config.get(key), f"orchestrator.operators.rollout.config.{key}", 1)
    attempts = config["num_epochs"] * ((counts["train"] + config["batch_size"] - 1) // config["batch_size"])
    loop = value.get("loop")
    if not isinstance(loop, dict):
        raise ExperimentError("Epoch scheduling requires loop configuration")
    if loop.get("max_attempts") is not None and (
        type(loop["max_attempts"]) is not int or loop["max_attempts"] not in (0, attempts)
    ):
        raise ExperimentError("loop.max_attempts must match complete training epochs, or be 0 for baseline/transfer")
    if loop.get("max_attempts") is None:
        loop["max_attempts"] = attempts


def _validate_roles(value, target, resource_profile, selected, evaluation_only, base_dir, *, task_kind=None):
    from corsi.adapters.worker.client import AgentClient
    from corsi.application.harness import normalize_target, worker_selection

    roles = {}
    worker_options = None
    runtime = target["runtime"]
    for role in ("target",) if evaluation_only else ("target", "worker"):
        if role == "target":
            if "worker_execution" in runtime:
                raise ExperimentError("Use worker.execution; worker_execution is a frozen Recipe field")
            if "backend" in runtime or "environment" in runtime:
                raise ExperimentError("Set Target backend and environment in target")
            config = dict(runtime)
            backend = target["backend"]
            environment = target.get("environment")
        else:
            raw_worker = value.get("worker") or {}
            if "worker_execution" in raw_worker:
                raise ExperimentError("Use worker.execution; worker_execution is a frozen Recipe field")
            from corsi.application.harness import effective_worker

            worker_options = worker_selection(target, value["orchestrator"]["operators"], worker=raw_worker)
            worker_meta = effective_worker(target["backend"], raw_worker, operators=value["orchestrator"]["operators"])
            if worker_meta["client"] == "corsi.substrate.metering.model_client:AgentCoreClient":
                from corsi.application.harness import _agent_core_client_config, _worker_named_models
                from corsi.substrate.configuration import ConfigurationError
                from corsi.substrate.metering.model_client import AgentCoreClient

                try:
                    worker_model_opts = {k: v for k, v in raw_worker.items() if k not in ("backend", "operations")}
                    main_cfg = _agent_core_client_config(worker_model_opts, allow_models=True)
                    AgentCoreClient.normalize_config(main_cfg, base_dir=base_dir)
                    named_cfgs = _worker_named_models(raw_worker)
                    for model_key, sub_cfg in named_cfgs.items():
                        try:
                            AgentCoreClient.normalize_config(sub_cfg, base_dir=base_dir)
                        except (ConfigurationError, ValueError) as exc:
                            raise ExperimentError(f"worker.models.{model_key}: {exc}") from exc
                except ExperimentError:
                    raise
                except (ConfigurationError, ValueError) as exc:
                    raise ExperimentError(str(exc)) from exc
                worker_options["operations"] = ("ask",)
                roles[role] = {
                    "backend": worker_options.get("backend", target["backend"]),
                    "execution": "process",
                    "image": None,
                    "operations": {"ask": {}},
                }
                continue
            if raw_worker.get("models") is not None:
                raise ExperimentError(
                    "worker.models requires a metered model Worker (e.g. wallace_agent_proposer)"
                )
            config = dict(worker_options)
            config.pop("models", None)
            backend = config.pop("backend")
            environment = config.pop("environment", None)
            image = config.get("container_image")
            if image and environment is not None:
                raise ExperimentError("Worker cannot select both an image and a local environment")
            if image is None:
                config.pop("container_image", None)
            if environment is not None and not harness(backend).external:
                raise ExperimentError("Bundled Worker uses the main environment")
            if environment is None and backend == target["backend"]:
                environment = target.get("environment")
            execution = config.pop("execution", None)
            if backend == "jiuwenswarm":
                config["worker_execution"] = execution
            config["backend"] = backend
        if role == "target" and backend == "jiuwenswarm-source":
            explicit = target.get("resources")
            previous = config.pop("source_resources", None)
            if explicit is not None and previous not in (None, resource_profile):
                raise ExperimentError("JiuwenSwarm source resource profile differs from Target configuration")
            if explicit is None and previous == "joint" and resource_profile == "text":
                for key in ("source_resources", "prompt_profile", "prompt_profile_identity"):
                    config.pop(key, None)
                    runtime.pop(key, None)
            if resource_profile != "text":
                config["source_resources"] = resource_profile
        if harness(backend).external and not (
            config.get("container_image")
            or config.get("worker_execution") == "acp"
            or harness(backend).transport == "acp"
        ):
            if not environment:
                raise ExperimentError("YAML external harness requires a managed environment or ACP transport")
            config.update(source_dir=".", python_executable="python")
        if role == "target":
            try:
                normalized = normalize_target(backend, {}, config, base_dir, selected=selected)
            except FileNotFoundError as exc:
                if backend != "jiuwenswarm-source" or not config.get("source_environment"):
                    raise
                raise MissingManagedEnvironment(
                    f"Prepare the JiuwenSwarm source environment at {config['source_environment']} "
                    "with corsi agent setup --backend jiuwenswarm-source --directory PATH"
                ) from exc
        else:
            normalized = AgentClient.normalize_config(config, base_dir=base_dir)
            if "ask" not in normalized["operations"]:
                raise ExperimentError("Experiment evolution requires a Worker with ask enabled")
            worker_options["operations"] = normalized["operations"]
        role_options = runtime if role == "target" else worker_options
        if "runtime_identity" in normalized:
            role_options["runtime_identity"] = deepcopy(normalized["runtime_identity"])
        if "source_build_identity" in normalized:
            for key in ("source_environment", "source_build_identity"):
                role_options[key] = deepcopy(normalized[key])
        if role == "target" and backend == "jiuwenswarm-source" and resource_profile != "text":
            for key in ("source_resources", "prompt_profile", "prompt_profile_identity"):
                if key in normalized:
                    role_options[key] = deepcopy(normalized[key])
        budget_fields = ("max_turns", "timeout", "max_calls")
        if role != "target" or not selected.target_options:
            role_options.update({key: normalized[key] for key in budget_fields if key in normalized})
        elif "timeout" in normalized:
            runtime["timeout"] = normalized["timeout"]
        from corsi.substrate.sandbox.options import broker_options

        role_options.update(broker_options(normalized))
        container = normalized.get("container_image") or normalized.get("sandbox_backend")
        role_info = {
            **broker_options(normalized),
            "backend": backend,
            "execution": "container" if container else "process",
            "image": normalized.get("container_image"),
        }
        if role == "worker":
            from corsi.harness.worker_options import operation_config

            role_info["operations"] = {}
            for operation in normalized["operations"]:
                budget = operation_config(normalized, operation)
                role_info["operations"][operation] = {key: budget[key] for key in budget_fields if key in budget}
                if role_info["execution"] == "container":
                    role_info["operations"][operation].setdefault("max_calls", budget.get("max_turns"))
        else:
            role_info["budget"] = {key: normalized[key] for key in budget_fields if key in normalized}
        roles[role] = role_info
        if (
            role == "target"
            and backend == "jiuwenswarm"
            and config.get("prompt_profile") in ("qa_text_v1", "qa_skill_v1")
        ):
            runtime["prompt_profile_identity"] = deepcopy(normalized["prompt_profile_identity"])
    return roles, worker_options


def _validate_config(value, path, sources, *, pythonpath_override=None):
    from corsi.application.recipe.loader import infer_strategy
    from corsi.application.recipe.resolver import expand_agent_recipe

    value = deepcopy(value)
    _no_secrets(value)
    _keys(value, TOP_LEVEL_KEYS, "experiment")
    base_dir = Path(path).resolve().parent
    from corsi.substrate.configuration import ConfigurationError, dedupe_warnings
    from corsi.substrate.process.pythonpath import (
        WorkspaceImportScope,
        effective_pythonpath_override,
        normalize_pythonpath,
    )

    effective_override = effective_pythonpath_override(pythonpath_override)
    extra_pythonpath: list[str] = []
    if effective_override is not None:
        extra_pythonpath = list(effective_override)
        if not value.get("pythonpath"):
            value.pop("pythonpath", None)
    elif "pythonpath" in value and value.get("pythonpath") is not None:
        try:
            extra_pythonpath = normalize_pythonpath(value["pythonpath"], base_dir=base_dir)
        except ConfigurationError as exc:
            raise ExperimentError(f"{exc.path}: {exc.reason}") from exc
        if extra_pythonpath:
            value["pythonpath"] = extra_pythonpath
        else:
            value.pop("pythonpath", None)
    with WorkspaceImportScope(extra_pythonpath):
        value, provenance, preset_meta = expand_agent_recipe(value)
    if not isinstance(value.get("name"), str) or not value["name"].strip():
        raise ExperimentError("Experiment name is required")
    if "audit_initial_version" in value and not isinstance(value.get("audit_initial_version"), bool):
        raise ExperimentError("audit_initial_version must be a boolean")
    if "broker" in value and value["broker"] is not None:
        broker = value["broker"]
        _keys(broker, ("max_calls", "artifact_stores"), "broker")
        if "max_calls" in broker:
            integer(broker["max_calls"], "broker.max_calls", 1)
        if "artifact_stores" in broker:
            raise ExperimentError("Legacy Broker artifact_stores configuration is retired")
    if "sandbox" in value and value["sandbox"] is not None:
        from corsi.application.sandbox_environment import resolve_sandbox_environment

        resolve_sandbox_environment(value["sandbox"])
    target = value.get("target")
    _keys(target, TARGET_KEYS, "target")
    if target.get("kind") != "agent":
        raise ExperimentError(f"target.kind: expected 'agent', got {target.get('kind')!r}")
    runtime = target.setdefault("runtime", {})
    if not isinstance(runtime, dict):
        raise ExperimentError(f"target.runtime: expected a mapping, got {runtime!r}")
    evaluation = value.get("evaluation")
    _keys(
        evaluation,
        ("benchmark", "repetitions", "execution_timeout", "grading_timeout", "total_timeout", "recovery"),
        "evaluation",
    )
    if not isinstance(evaluation.get("benchmark"), dict):
        raise ExperimentError("evaluation.benchmark is required")
    benchmark_ref = evaluation["benchmark"]
    if "orchestrator" not in value:
        value["orchestrator"] = {"use": "evaluation", "config": {}, "operators": {}}
        provenance.setdefault("orchestrator.use", "default:framework")
    orchestrator = value.get("orchestrator")
    if isinstance(orchestrator, dict) and orchestrator.get("use") == "evaluation":
        orchestrator.setdefault("config", {})
        orchestrator.setdefault("operators", {})
        if "loop" not in value:
            value["loop"] = {}
        if isinstance(value.get("loop"), dict):
            value["loop"].setdefault("max_attempts", 0)
            value["loop"].setdefault("run_seed", 42)
            value["loop"].setdefault("max_retries", 0)
            value["loop"].setdefault("budget", {})
            provenance.setdefault("loop.max_attempts", "default:framework")
            provenance.setdefault("loop.run_seed", "default:framework")
            provenance.setdefault("loop.max_retries", "default:framework")
            provenance.setdefault("loop.budget", "default:framework")
        evaluation.setdefault("repetitions", 1)
    selected = harness(target.get("backend"))
    if target["backend"] == "codex":
        from corsi.harness.codex import LEGACY_ERROR

        components = target.get("components")
        if isinstance(components, dict) and any(
            isinstance(paths, list)
            and any(isinstance(resource, str) and resource.startswith("python_core/") for resource in paths)
            for paths in components.values()
        ):
            raise ExperimentError(LEGACY_ERROR)
    with WorkspaceImportScope(extra_pythonpath):
        entry, benchmark = _benchmark_config(benchmark_ref, base_dir)
        provider = entry.dataset_provider() if entry is not None else None
        task_kind = entry.task_kind if entry is not None else None
        if task_kind is None:
            task_kind = getattr(resolve_type(experiment_binding(benchmark_ref)), "task_kind", None)
    selected = task_harness(target["backend"], task_kind)
    from corsi.application.harness import effective_resource_profile, resource_declaration

    scope = value.get("scope")
    if scope is not None and not isinstance(scope, dict):
        raise ExperimentError(f"scope: expected a mapping, got {scope!r}")
    try:
        resource_profile = effective_resource_profile(target, scope)
    except ValueError as error:
        raise ExperimentError(str(error)) from error
    if resource_profile not in selected.resource_profiles:
        raise ExperimentError("Unknown harness resource profile")
    if not isinstance(orchestrator, dict):
        raise ExperimentError("orchestrator must be a mapping")
    _keys(orchestrator, ("use", "module", "name", "config", "operators"), "orchestrator")
    strategy = infer_strategy(orchestrator)
    if target["backend"] == "jiuwenswarm-source":
        from corsi.harness.jiuwenswarm.source import validate_experiment_profile

        validate_experiment_profile(resource_profile, task_kind, scope, strategy=strategy)
    try:
        declarations = resource_declaration(
            selected, target.get("components"), profile=resource_profile, runtime=runtime
        )
    except ValueError as error:
        raise ExperimentError(str(error)) from error
    if target["backend"] == "jiuwenswarm":
        from corsi.harness.jiuwenswarm import validate_experiment_profile

        target["components"] = declarations
        validate_experiment_profile(resource_profile, task_kind, runtime)
    elif "components" in target:
        if resource_profile not in selected.evolution_profiles:
            raise ExperimentError("Custom components require the isolated liteagent evolution profile")
        target["components"] = declarations
    if task_kind == "interactive_env" and runtime.get("container_image"):
        raise ExperimentError("interactive_env currently requires host execution")
    if target.get("seed") is not None:
        from corsi.application.harness import collect_seed_overlay

        if not isinstance(target["seed"], str) or not target["seed"].strip():
            raise ExperimentError("target.seed must be a nonempty directory path")
        collect_seed_overlay(target["seed"], selected, profile=resource_profile, runtime=runtime)
    evaluation_only = (value.get("loop") or {}).get("max_attempts") == 0
    from corsi.adapters.benchmark.pinned_data import full_pool

    counts = benchmark.get("counts", dict(train=0, val=0, test=0))
    validate_splits = getattr(provider, "validate_run_splits", None)
    train_only_search = (
        validate_splits(benchmark, evaluation_only=evaluation_only, strategy=strategy)
        if validate_splits is not None
        else False
    )
    if not full_pool(counts):
        valid_counts = isinstance(counts, dict) and set(counts) == {"train", "val", "test"}
        if not valid_counts or any(type(count) is not int or count < 0 for count in counts.values()):
            raise ExperimentError("Benchmark counts must be three nonnegative integers or all for every split")
    from corsi.orchestration.assembly import (
        configurable_bindings,
        load,
        reconcile_orchestrator_config,
        validate_orchestrator_binding,
    )

    warnings_list = []
    with WorkspaceImportScope(extra_pythonpath):
        try:
            validated_orch = validate_orchestrator_binding(orchestrator, frozen=False)
        except ConfigurationError as exc:
            raise ExperimentError(f"{exc.path}: {exc.reason}") from exc
        use = validated_orch.get("use")
        is_eval = use == "evaluation"
        if evaluation_only != is_eval:
            raise ExperimentError("orchestrator.use: evaluation requires loop.max_attempts=0")
        orch_entry = load(validated_orch)
        configurable_bindings(validated_orch, orchestrator.get("operators"))
        orch_config = dict(orchestrator.get("config", {}))
        scope_modules = scope.get("modules") if isinstance(scope, dict) else None
        inherit_modules = use == "modular_rsi" and not orch_config.get("modules")
        if inherit_modules and isinstance(scope_modules, dict) and scope_modules:
            orch_config["modules"] = deepcopy(scope_modules)
        try:
            orchestrator["config"] = reconcile_orchestrator_config(
                validated_orch, orch_entry, orch_config, frozen=False
            )
        except ConfigurationError as exc:
            raise ExperimentError(f"{exc.path}: {exc.reason}") from exc
        if validated_orch.get("module"):
            orchestrator["module"] = validated_orch["module"]
            orchestrator["name"] = validated_orch["name"]
        if not counts["train"] or (not train_only_search and not counts["val"]):
            if not evaluation_only:
                raise ExperimentError("Evaluation-only datasets require zero evolution (loop.max_attempts=0)")
        if not evaluation_only:
            _validate_epoch_batch_rollout(value, counts)
        if target.get("resources") in ("benchmark-initial", "benchmark-evolution"):
            loop = value.get("loop")
            if not isinstance(loop, dict):
                raise ExperimentError("benchmark-initial/benchmark-evolution requires a loop configuration")
            if target["resources"] == "benchmark-initial" and loop.get("max_attempts") != 0:
                raise ExperimentError("Native initial baseline requires zero evolution")
            if runtime.get("container_image") and (
                runtime.get("enable_file_tools") is not True or runtime.get("model_only_network") is not True
            ):
                raise ExperimentError(
                    "Containerized supplied-context baseline requires file tools and model-only network"
                )
        if scope is not None and not evaluation_only:
            from corsi.application.evolution import compile_policy
            from corsi.application.harness import validate_evolution_profile

            try:
                _, operators = compile_policy(
                    value,
                    selected.no_access,
                    declarations,
                    instruction_file=selected.instruction_file,
                    evolution_paths=selected.evolution_paths,
                    backend=target["backend"],
                    warnings=warnings_list,
                )
            except ConfigurationError as exc:
                if exc.path.startswith(("orchestrator.", "scope.")):
                    raise ExperimentError(f"{exc.path}: {exc.reason}") from exc
                raise ExperimentError(f"scope.{exc.path}: {exc.reason}") from exc
            try:
                validate_evolution_profile(target, value.get("worker"), scope, strategy=strategy, operators=operators)
            except ValueError as exc:
                raise ExperimentError(str(exc)) from exc
        elif target["backend"] == "jiuwenswarm" and (value.get("loop") or {}).get("max_attempts") != 0:
            raise ExperimentError("JiuwenSwarm nonzero attempts require an explicit scope policy")
        if (
            target.get("resources") == "benchmark-evolution"
            and (value.get("loop") or {}).get("max_attempts") != 0
            and not scope
        ):
            raise ExperimentError("Evolution profile requires an explicit scope policy or --from-run transfer")
        if task_kind not in selected.task_kinds:
            raise ExperimentError("Harness does not support this benchmark task kind")
        roles, worker_options = _validate_roles(
            value, target, resource_profile, selected, evaluation_only, base_dir, task_kind=task_kind
        )
    if evaluation_only and "worker" not in value:
        value["worker"] = {}
    if not selected.external and target.get("environment") is not None:
        raise ExperimentError("Bundled harness uses the main environment")
    _keys(
        value.get("loop"),
        (
            "max_attempts",
            "run_seed",
            "stage_timeout",
            "max_retries",
            "total_timeout",
            "budget",
            "scheduling",
            "candidate_train",
            "stage_overrides",
        ),
        "loop",
    )
    _normalize_run_options(value)
    loop = value["loop"]
    for stage, binding in (orchestrator.get("operators") or {}).items():
        _validate_operator_binding(stage, binding)
    from corsi.adapters.benchmark.lifecycle import validate_benchmark_experiment

    validate_benchmark_experiment(value)
    prompt = target.get("system_prompt")
    if prompt is None:
        if not selected.preserve_instruction:
            raise ExperimentError("A neutral target.system_prompt is required")
    elif not isinstance(prompt, str) or (not selected.preserve_instruction and not prompt.strip()):
        raise ExperimentError("A neutral target.system_prompt is required")
    if target["backend"] == "jiuwenswarm-source":
        from corsi.harness.jiuwenswarm.source import validate_experiment_instruction

        validate_experiment_instruction(resource_profile, prompt or "")
    if worker_options is not None:
        value["worker"] = worker_options

    return dict(
        config=value,
        sha256=_config_digest(value),
        sources=sources,
        roles=roles,
        warnings=dedupe_warnings(warnings_list),
        provenance=provenance,
        preset=preset_meta,
    )


def _config_digest(value):
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def plan_experiment(
    path,
    destination,
    *,
    frozen=None,
    operation=None,
    transfer=None,
    cancelled=lambda: False,
):
    """Compile future inputs by inspecting the selected Benchmark without creating directories."""
    from corsi.substrate.process.pythonpath import WorkspaceImportScope, effective_pythonpath_override

    effective_override = effective_pythonpath_override()
    resolved = frozen
    if resolved is None:
        from corsi.application.harness import bind_host_environments

        resolved = load_experiment(path, pythonpath_override=effective_override)
        bind_host_environments(resolved["config"], operation=operation)
        resolved["sha256"] = _config_digest(resolved["config"])
    path = _config_path(path)
    from corsi.application.recipe.composition import validate_action

    if operation is not None:
        validate_action(resolved, operation)
    if transfer is not None:
        if not isinstance(transfer, dict) or not isinstance(transfer.get("from"), str) or not transfer["from"].strip():
            raise ExperimentError("Frozen transfer requires a source run path")
        if resolved["config"]["loop"]["max_attempts"] != 0:
            raise ExperimentError("Frozen transfer requires an evaluation configuration (loop.max_attempts=0)")
    config = effective_experiment_config(deepcopy(resolved["config"]), operation)
    target = config["target"]
    runtime = target.setdefault("runtime", {})
    benchmark = config["evaluation"]["benchmark"]
    if frozen is not None:
        from corsi.harness.project_source import SOURCE_BACKENDS, current_source_path

        backend = target["backend"]
        if backend in SOURCE_BACKENDS and "source_layout" not in runtime.get("source_build_identity", {}):
            components = target.get("components") or {}
            if "code" in components:
                components["code"] = [current_source_path(item, backend) for item in components["code"]]
            modules = (config.get("scope") or {}).get("modules") or {}
            for name, paths in modules.items():
                modules[name] = [current_source_path(item, backend) for item in paths]
            if (config.get("orchestrator") or {}).get("use") == "modular_rsi":
                orch_modules = (config["orchestrator"].get("config") or {}).get("modules") or {}
                for name, paths in orch_modules.items():
                    orch_modules[name] = [current_source_path(item, backend) for item in paths]
    _require_active_data_source(benchmark["config"])
    native = {}
    from corsi.application.harness import (
        ACE_REFLECTION_GRADER,
        _recipe,
        container_only_target,
        effective_resource_profile,
        experiment_harness,
        host_paths,
        normalize_target,
        resource_declaration,
        worker_selection,
    )

    selected = experiment_harness(target["backend"], benchmark)
    worker_options = None
    if config["orchestrator"].get("use") != "evaluation":
        worker_options = worker_selection(target, config["orchestrator"]["operators"], worker=config.get("worker"))
    if (
        selected.external
        and target.get("environment") is not None
        and not container_only_target(config, worker_options, has_transfer=transfer is not None)
    ):
        try:
            native = host_paths(target["backend"], target["environment"])
        except FileNotFoundError as exc:
            raise MissingManagedEnvironment(
                f"Prepare the {target['backend']} environment at {target['environment']} "
                f"with corsi agent setup --backend {target['backend']} --directory PATH"
            ) from exc

    transfer_meta = None
    resource_transfer = transfer is not None
    transferred = root_files = None
    if resource_transfer:
        from corsi.application.resource_transfer import rebase_source_export, selected_resources

        transfer_meta, transferred, root_files = selected_resources(
            transfer["from"], transfer.get("resources")
        )
        source_target = transfer_meta["target_adapter"]
        target_config = normalize_target(
            target["backend"], native, runtime,
            Path(path).resolve().parent, selected=selected,
        )
        if source_target["config"] != target_config:
            raise ExperimentError(
                "Frozen resource transfer requires identical Task model references and execution budgets"
            )
        from corsi.harness.components import component_for

        allowed = resource_declaration(
            selected,
            target.get("components"),
            profile=effective_resource_profile(target, config.get("scope")),
            runtime=runtime,
        )
        transferred, root_files, removed = rebase_source_export(
            transferred,
            root_files,
            transfer_meta.get("removed", ()),
            target["backend"],
        )
        effective_resources = transfer_meta["resources"]
        if any(
            component_for(item, allowed) not in effective_resources for item in set(transferred) | set(removed)
        ):
            raise ExperimentError("Transferred file is outside the destination resource declaration")
        prompt = target.get("system_prompt")
    else:
        prompt = target.get("system_prompt")
    provider = dataset_provider(benchmark)
    planner = getattr(provider, "plan_dataset", None)
    name = experiment_name(benchmark)
    sources = resolved.get("sources") or []
    source = sources[0] if sources else {"path": path}
    dataset_plan = (
        planner(
            deepcopy(benchmark["config"]),
            dict(benchmark=name, base_dir=Path(source["path"]).resolve().parent, cancelled=cancelled),
        )
        if callable(planner)
        else None
    )
    if dataset_plan is not None:
        if not isinstance(dataset_plan, dict) or not isinstance(dataset_plan.get("data"), dict):
            raise ExperimentError("Benchmark dataset plan must declare a data mapping")
        if dataset_plan.get("generated_resources") and not callable(getattr(provider, "materialize_dataset", None)):
            raise ExperimentError("Generated Benchmark resources require materialize_dataset")
        json.dumps(dataset_plan, allow_nan=False)
        verify_dataset_inputs(dataset_plan)
    definition = (
        {"benchmark": name, **dataset_plan["data"]}
        if dataset_plan is not None
        else dict(kind="embedded", benchmark=name, files={})
    )
    grading = dict(benchmark=experiment_binding(benchmark))
    if dataset_plan is not None and "recipe_config" in dataset_plan:
        grading["benchmark"] = dict(grading["benchmark"], config=dataset_plan["recipe_config"])
    evaluation_options = {key: val for key, val in config["evaluation"].items() if key != "benchmark"}
    profile = dict(
        benchmark=benchmark,
        dataset_plan=dataset_plan,
        grading=grading,
        runtime=runtime,
        worker=deepcopy(worker_options) if worker_options is not None else {},
        loop=config["loop"],
        evaluation=evaluation_options,
        operators=config["orchestrator"]["operators"],
        orchestrator=config["orchestrator"],
        system_prompt=prompt,
        resources=effective_resource_profile(target, config.get("scope")),
        seed=target.get("seed"),
        scope=config.get("scope"),
        components=target.get("components"),
    )
    if config.get("pythonpath"):
        profile["pythonpath"] = list(config["pythonpath"])
    staged_files = None
    if profile["seed"]:
        from corsi.adapters.benchmark.pinned_data import digest
        from corsi.application.harness import collect_seed_overlay
        from corsi.harness.registry import resolve as resolve_ref

        base_files = (
            list(resolve_ref(selected.resource_inventory)(profile["resources"]))
            if selected.resource_inventory
            else []
        )
        seed_overlay = collect_seed_overlay(
            profile["seed"], selected, profile=profile["resources"], runtime=runtime
        )
        profile["seed_checksums"] = {rel: digest(content) for rel, content in sorted(seed_overlay.items())}
        staged_files = sorted(set(base_files) | set(seed_overlay))
    with WorkspaceImportScope(effective_override or config.get("pythonpath") or ()):
        recipe = _recipe(
            target["backend"],
            selected,
            native,
            profile,
            grading,
            staged_files=staged_files,
        )
    recipe["name"] = config["name"]
    generated = [
        dict(
            field="target.source",
            path=str(Path(destination).resolve() / "source"),
            kind="directory",
        ),
    ]
    benchmark_field = "evaluation.benchmark.config."
    benchmark_reference = recipe["evaluation"]["benchmark"]
    if (
        benchmark_reference.get("module"),
        benchmark_reference.get("name"),
    ) == ACE_REFLECTION_GRADER:
        benchmark_field += "benchmark.config."
    for item in (dataset_plan or {}).get("generated_resources", ()):
        resource_path = Path(item["path"])
        if resource_path.is_absolute() or not resource_path.parts or ".." in resource_path.parts:
            raise ExperimentError("Generated Benchmark resources require a distinct relative input path")
        if resource_path.parts[0] in ("source", "recipe.yaml", "resolved-experiment.yaml", "resolved-experiment.json"):
            raise ExperimentError("Generated Benchmark resources require a distinct relative input path")
        generated.append(
            dict(
                item,
                field=benchmark_field + item["field"],
                path=str(Path(destination).resolve() / resource_path),
            )
        )
    from corsi.substrate.configuration import dedupe_warnings

    return dict(
        resolved=resolved,
        profile=profile,
        recipe=recipe,
        data_plan=definition,
        generated_resources=generated,
        base_dir=str(Path(destination).resolve()),
        transfer=transfer_meta,
        resource_transfer=resource_transfer,
        prompt=prompt,
        transferred=transferred if resource_transfer else None,
        root_files=root_files if resource_transfer else None,
        warnings=dedupe_warnings(resolved.get("warnings", ())),
    )


def validate_experiment(
    path,
    destination,
    *,
    run_dir=None,
    dataset_cache=None,
    offline=False,
    cancelled=lambda: False,
    frozen=None,
    operation=None,
    transfer=None,
    pythonpath_override=None,
):
    from corsi.application.doctor import PreflightError, environment_checks, failed
    from corsi.kernel.recipe import normalize_recipe
    from corsi.substrate.configuration import dedupe_warnings
    from corsi.substrate.process.pythonpath import effective_pythonpath_override, override_pythonpath

    effective_override = effective_pythonpath_override(pythonpath_override)
    with override_pythonpath(effective_override):
        plan = plan_experiment(
            path, destination, frozen=frozen, operation=operation, transfer=transfer, cancelled=cancelled
        )
        resolved_cfg = plan["resolved"]["config"]
        target_rt = (resolved_cfg.get("target") or {}).get("runtime") or {}
        worker_cfg = resolved_cfg.get("worker") or {}
        metering_mode = target_rt.get("metering") or worker_cfg.get("metering")
        if metering_mode is not None:
            from corsi.harness.transport.base import validate_metering_preflight

            try:
                validate_metering_preflight(
                    metering=metering_mode,
                    capture_rl_trajectories=bool(
                        target_rt.get("capture_rl_trajectories") or worker_cfg.get("capture_rl_trajectories")
                    ),
                    requires_usage=bool(target_rt.get("requires_usage") or worker_cfg.get("requires_usage")),
                )
            except ValueError as exc:
                raise ExperimentError(str(exc)) from exc
        external_host_auth = bool(
            target_rt.get("external_host_auth") or worker_cfg.get("external_host_auth")
        )
        if external_host_auth:
            from corsi.substrate.storage.policy_guard import PolicyDegradationError, enforce_host_harness_trust
            from corsi.substrate.storage.scope_guard import advisory_high_risk_editable_patterns

            sandbox_cfg = resolved_cfg.get("sandbox") or {}
            isolation_level = (
                sandbox_cfg.get("isolation_level")
                or target_rt.get("isolation_level")
                or ("runc" if target_rt.get("container_image") else "os_light")
            )
            editable_globs = (resolved_cfg.get("scope") or {}).get("editable") or ()
            try:
                trust = enforce_host_harness_trust(
                    external_host_auth=True,
                    isolation_level=isolation_level,
                    trust_host_harness=bool(
                        target_rt.get("trust_host_harness") or worker_cfg.get("trust_host_harness")
                    ),
                    is_research_benchmark=bool(target_rt.get("is_research_benchmark")),
                    has_source_build=bool(target_rt.get("has_source_build")),
                    has_high_risk_editable=bool(advisory_high_risk_editable_patterns(editable_globs)),
                )
            except PolicyDegradationError as exc:
                raise ExperimentError(str(exc)) from exc
            if trust.get("auth_trust_tag"):
                plan["resolved"]["auth_trust_tag"] = trust["auth_trust_tag"]
        recipe_for_validation = deepcopy(plan["recipe"])
        resolved = normalize_recipe(
            recipe_for_validation,
            base_dir=plan["base_dir"],
            cancelled=cancelled,
            frozen=frozen is not None,
            pythonpath_override=effective_override,
        )
    plan["warnings"] = dedupe_warnings([*plan.get("warnings", ()), *resolved.warnings])
    checks = environment_checks(
        resolved.config,
        run_dir=run_dir,
        planned=True,
        offline=offline,
        dataset_cache=dataset_cache,
        data_plan=plan["data_plan"],
        input_resources=resolved.input_resources,
        generated_resources=plan.get("generated_resources", ()),
    )
    if operation == "run" and frozen is None:
        from corsi.adapters.benchmark.lifecycle import benchmark_broker_readiness

        checks.extend(benchmark_broker_readiness(plan["resolved"]["config"]))
    if failed(checks):
        raise PreflightError(checks)
    if cancelled():
        raise InterruptedError("Experiment validation cancelled")
    plan["checked_recipe"] = resolved
    return plan


def prepare_experiment(
    path, destination, *, dataset_cache=None, offline=False, transfer=None, cancelled=lambda: False
):
    plan = validate_experiment(
        path,
        destination,
        dataset_cache=dataset_cache,
        offline=offline,
        cancelled=cancelled,
        operation="prepare",
        transfer=transfer,
    )
    return prepare_validated_experiment(
        plan, destination, dataset_cache=dataset_cache, offline=offline, cancelled=cancelled
    )


def prepare_validated_experiment(plan, destination, *, dataset_cache=None, offline=False, cancelled=lambda: False):
    """Materialize a plan returned by validate_experiment into a staging directory.

    Use the same input settings as validation. The staging directory can differ
    from the planned destination and may contain partial files on failure.
    The caller owns publication and cleanup.
    """
    from corsi.application.harness import container_only_target, prepare_profile

    config = deepcopy(plan["resolved"]["config"])
    resolved, profile = plan["resolved"], plan["profile"]
    target = config["target"]
    transfer_meta, resource_transfer = plan["transfer"], plan["resource_transfer"]
    transferred, root_files = plan["transferred"], plan["root_files"]
    from corsi.substrate.process.pythonpath import WorkspaceImportScope, effective_pythonpath_override

    with WorkspaceImportScope(effective_pythonpath_override() or config.get("pythonpath") or ()):
        recipe_path = prepare_profile(
            destination,
            backend=target["backend"],
            source_dir=None,
            python_executable=None,
            environment=target.get("environment"),
            dataset_cache=dataset_cache,
            offline=offline,
            cancelled=cancelled,
            profile=profile,
            container_only=container_only_target(
                config, worker=config.get("worker"), has_transfer=transfer_meta is not None
            ),
        )
    from corsi.application.doctor import PreflightError, failed, input_resource_checks

    prepared = plan["checked_recipe"]
    resources = deepcopy(prepared.input_resources)
    actual_config = deepcopy(prepared.config)
    planned_root = Path(plan["base_dir"])
    actual_root = Path(destination).resolve()

    def prepared_path(item):
        current = Path(item)
        if current.is_relative_to(planned_root):
            return str(actual_root / current.relative_to(planned_root))
        return str(current)

    actual_config["target"]["source"] = prepared_path(actual_config["target"]["source"])
    for items in (resources or {}).values():
        for item in items or ():
            item["path"] = prepared_path(item["path"])
    checks = input_resource_checks(actual_config, resources)
    if failed(checks):
        raise PreflightError(checks)
    recipe = yaml.safe_load(recipe_path.read_text(encoding="utf-8"))
    recipe["name"] = config["name"]
    if recipe != plan["recipe"]:
        raise ExperimentError("Prepared Recipe differs from the validated memory plan")
    recipe_path.write_text(yaml.safe_dump(recipe, sort_keys=False), encoding="utf-8")
    if transfer_meta is not None:
        from corsi.application.resource_transfer import install_resources

        install_resources(recipe_path.parent / "source", transferred, root_files, transfer_meta["resources"])
        (recipe_path.parent / "transfer-provenance.json").write_text(
            json.dumps(transfer_meta, indent=2), encoding="utf-8"
        )
    resolved_for_output = deepcopy(resolved)
    if prepared.config["orchestrator"].get("module") and prepared.config["orchestrator"].get("normal_endings"):
        resolved_for_output["config"]["orchestrator"]["normal_endings"] = list(
            prepared.config["orchestrator"]["normal_endings"]
        )
    (recipe_path.parent / "resolved-experiment.yaml").write_text(
        yaml.safe_dump(resolved_for_output["config"], sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    (recipe_path.parent / "resolved-experiment.json").write_text(
        json.dumps(resolved_for_output, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if resource_transfer and target_reference(prepared.config["target"]["adapter"]) != target_reference(
        transfer_meta["target_adapter"]
    ):
        raise ExperimentError("Frozen transfer requires the original Target adapter")
    return recipe_path
