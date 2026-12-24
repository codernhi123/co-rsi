# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Options shared by native Harness Targets and Workers."""

import os
from pathlib import Path
from urllib.parse import urlparse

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
        if key == "score_on_execution_timeout":
            raise ValueError("Legacy Broker execution timeout scoring policy is retired")
        result[key] = True
    return result


_SHARED_TRANSPORT_KEYS = (
    "transport",
    "acp_command",
    "acp_backend",
    "candidate_binary",
    "metering",
    "capture_rl_trajectories",
    "requires_usage",
    "external_host_auth",
    "trust_host_harness",
    "is_research_benchmark",
    "has_source_build",
    "isolation_level",
    "gateway_url",
)


def _extract_shared_transport_options(config):
    """Validate and extract shared ACP, metering, and D3 trust-gate options."""
    extracted = {}
    for key in _SHARED_TRANSPORT_KEYS:
        if key not in config:
            continue
        value = config[key]
        if key == "transport":
            if value not in ("native", "acp", "command"):
                raise ValueError(f"Unsupported transport: {value!r}")
            extracted[key] = value
        elif key == "acp_command":
            if value is not None:
                is_valid_cmd = (
                    isinstance(value, (list, tuple))
                    and bool(value)
                    and all(isinstance(x, str) and x for x in value)
                )
                if not is_valid_cmd:
                    raise ValueError("acp_command must be a non-empty sequence of strings")
                extracted[key] = list(value)
        elif key == "acp_backend":
            if value is not None:
                extracted[key] = text(value, "acp_backend")
        elif key == "candidate_binary":
            if value is not None:
                extracted[key] = text(value, "candidate_binary")
        elif key == "metering":
            if value not in ("gateway", "external", "none"):
                raise ValueError(f"Unsupported metering mode: {value!r}")
            extracted[key] = value
        elif key == "isolation_level":
            if value is not None:
                extracted[key] = text(value, "isolation_level")
        elif key == "gateway_url":
            if value is not None:
                raw_url = text(value, "gateway_url").strip()
                parsed = urlparse(raw_url)
                if parsed.scheme not in ("ws", "wss") or not parsed.hostname:
                    raise ValueError(f"gateway_url must be a ws:// or wss:// URL with host, got {value!r}")
                extracted[key] = raw_url
        else:
            if not isinstance(value, bool):
                raise ValueError(f"{key} must be boolean")
            extracted[key] = value
    return extracted


def normalize_native(config, base_dir):
    if not isinstance(config, dict):
        raise ValueError("Harness configuration must be a mapping")
    backend = config.get("backend", "liteagent")
    selected = harness(backend)
    worker_execution = config.get("worker_execution")
    if worker_execution is not None and (
        backend != "jiuwenswarm" or worker_execution not in ("acp", "process")
    ):
        raise ValueError("worker_execution requires JiuwenSwarm acp or process")
    paths = ("source_dir", "python_executable", "environment")
    transport_options = _extract_shared_transport_options(config)
    shared_keys = ("backend", "worker_execution", *paths, *BROKER_OPTIONS, *_SHARED_TRANSPORT_KEYS)
    backend_options = {key: value for key, value in config.items() if key not in shared_keys}
    result = resolve(selected.normalize)(backend_options, base_dir=base_dir)
    result.update(backend=backend, **{key: config.get(key) for key in paths})
    result.update(transport_options)
    managed = broker_options(config)
    if managed and not result.get("container_image"):
        raise ValueError("Broker resource and model options require a container image")
    result.update(managed)
    if worker_execution is not None:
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
        result.get("container_image")
        or selected.transport == "acp"
        or (backend == "jiuwenswarm" and worker_execution == "acp")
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
