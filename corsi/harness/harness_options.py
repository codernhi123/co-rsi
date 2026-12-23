# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Options shared by native Harness Targets and Workers."""

import os
from pathlib import Path

from corsi.harness.registry import harness, resolve
from corsi.substrate.configuration import text
from corsi.substrate.sandbox.gateways.local import TASK_MODEL_ADDRESS, TASK_MODEL_TOKEN
from corsi.substrate.sandbox.options import BROKER_OPTIONS, broker_options


def normalize_native_target(config, base_dir):
    """Validate Target failure policy separately from shared Harness options."""
    if not isinstance(config, dict):
        return normalize_native(config, base_dir)
    options = dict(config)
    task_failure_policies = {
        key: options.pop(key, False) for key in ("score_on_model_call_budget", "score_on_execution_timeout")
    }
    result = normalize_native(options, base_dir)
    for key, enabled in task_failure_policies.items():
        if not isinstance(enabled, bool):
            raise ValueError(f"{key} must be boolean")
        if not enabled:
            continue
        if not result.get("container_image") or not result.get("trusted_model_gateway"):
            raise ValueError(f"{key} requires a Broker Task with the trusted model gateway")
        if key == "score_on_execution_timeout" and not harness(result["backend"]).scoreable_execution_timeout:
            raise ValueError("Selected Harness cannot verify execution timeouts for scoring")
        result[key] = True
    return result


def normalize_native(config, base_dir):
    if not isinstance(config, dict):
        raise ValueError("Harness configuration must be a mapping")
    backend = config.get("backend", "liteagent")
    selected = harness(backend)
    worker_execution = config.get("worker_execution")
    if worker_execution is not None and (backend != "jiuwenswarm" or worker_execution not in ("broker", "process")):
        raise ValueError("worker_execution requires JiuwenSwarm broker or process")
    paths = ("source_dir", "python_executable", "environment")
    if backend == "jiuwenswarm" and worker_execution == "broker" and any(config.get(key) is not None for key in paths):
        raise ValueError("JiuwenSwarm Broker Worker uses its Task image, not host backend paths")
    shared_keys = ("backend", "worker_execution", *paths, *BROKER_OPTIONS)
    backend_options = {key: value for key, value in config.items() if key not in shared_keys}
    result = resolve(selected.normalize)(backend_options, base_dir=base_dir)
    result.update(backend=backend, **{key: config.get(key) for key in paths})
    managed = broker_options(config)
    if managed and not result.get("container_image"):
        raise ValueError("Broker resource and model options require a container image")
    result.update(managed)
    if worker_execution is not None:
        if worker_execution == "broker" and not result.get("container_image"):
            raise ValueError("JiuwenSwarm Broker Worker requires a container_image")
        if worker_execution == "process" and result.get("container_image"):
            raise ValueError("JiuwenSwarm process Worker cannot use a container_image")
        result["worker_execution"] = worker_execution
    for key in ("source_dir", "python_executable", "environment"):
        if result[key] is not None:
            text(result[key], key)
            path = Path(result[key])
            absolute = Path(os.path.abspath(Path(base_dir or Path.cwd()) / path if not path.is_absolute() else path))
            # Resolving a POSIX venv's python symlink selects the base interpreter
            # and silently loses all independently installed backend packages.
            result[key] = str(absolute if key == "python_executable" else absolute.resolve())
    if selected.external and not (
        result.get("container_image") or (backend == "jiuwenswarm" and worker_execution == "broker")
    ):
        if result["source_dir"] is None or result["python_executable"] is None:
            raise ValueError("External harness requires fixed source_dir and independent python_executable")
        if not selected.model_api and result["model_api"] != "auto":
            raise ValueError("Selected harness does not expose model_api")
    elif not selected.external and any(
        result[key] is not None for key in ("source_dir", "python_executable", "environment")
    ):
        raise ValueError("Bundled harness uses its own resources and current interpreter")
    return result


def native_llm(config):
    if config.get("environment") is not None and (
        config.get("worker_execution") != "broker" and not config.get("container_image")
    ):
        from corsi.harness.registry import resolve as resolve_environment_check

        check = resolve_environment_check(harness(config["backend"]).environment_check)
        checked = check(config["environment"])
        if any(checked[key] != config[key] for key in ("source_dir", "python_executable")):
            raise ValueError("Native backend paths differ from managed environment")
    if config.get("container_image"):
        llm = dict(
            api_key=TASK_MODEL_TOKEN,
            base_url=TASK_MODEL_ADDRESS,
            model_name=text(os.environ.get(config["model_env"]), "model_env"),
        )
    else:
        env_fields = (
            ("api_key", "api_key_env"),
            ("base_url", "base_url_env"),
            ("model_name", "model_env"),
        )
        llm = {key: text(os.environ.get(config[source]), source) for key, source in env_fields}
    llm["max_tokens"] = config["max_tokens"]
    if harness(config["backend"]).model_api:
        llm["model_api"] = (
            harness(config["backend"]).wire_api
            if config.get("container_image") and config["backend"] != "liteagent"
            else config["model_api"]
        )
        llm.update({key: config[key] for key in ("reasoning_effort", "llm_max_retries") if key in config})
    return llm


def native_options(config):
    selected = harness(config["backend"])
    if selected.execution_options:
        return resolve(selected.execution_options)(config)
    return default_execution_options(config)


def default_execution_options(config):
    options = dict(max_turns=config["max_turns"], timeout=config["timeout"])
    execution_fields = (
        "container_image",
        "enable_file_tools",
        "model_only_network",
        "trusted_model_gateway",
        "runtime_identity",
    )
    options.update({key: config[key] for key in execution_fields if key in config})
    if config.get("upstream_stream") and (config.get("trusted_model_gateway") or config["backend"] == "liteagent"):
        options["upstream_stream"] = True
    if "max_calls" in config and (config.get("container_image") or config["backend"] == "liteagent"):
        options["max_calls"] = config["max_calls"]
    if harness(config["backend"]).external:
        options.update(source_dir=config["source_dir"], python_executable=config["python_executable"])
        if config.get("container_image"):
            options.update(
                max_calls=config.get("max_calls", config["max_turns"]),
                gateway_reasoning_effort=config.get("reasoning_effort"),
            )
    return options
