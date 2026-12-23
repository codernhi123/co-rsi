# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Validate the optional Broker resource and model policies."""

import json
import math
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from corsi.substrate.configuration import fields, integer, number, text
from corsi.substrate.yaml_config import load_builtin_defaults

from .payload import ARTIFACT_LIMIT_CAPABILITY, MAX_EXECUTION_ARTIFACT_PATHS, relative_path

ROLE_UPSTREAM_CAPABILITY = "model_role_upstreams_v1"
RESOURCE_ENV = {
    "memory_mib": "CORSI_BROKER_MAX_MEMORY_MIB",
    "pids": "CORSI_BROKER_MAX_PIDS",
    "cpus": "CORSI_BROKER_MAX_CPUS",
}
BROKER_OPTIONS = (
    "container_resources",
    "gateway_binding",
    "model_request_timeout",
    "model_roles",
    "execution_artifacts",
    "max_artifact_bytes",
)
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
EXTERNAL_TASK_CAPABILITIES = {
    "external_tasks_v1",
    "physical_max_calls",
    "execution_artifacts_v1",
    "task_resources_v1",
    "model_role_policy_v1",
    ARTIFACT_LIMIT_CAPABILITY,
    ROLE_UPSTREAM_CAPABILITY,
}


def binding_name(value):
    if not isinstance(value, str) or _NAME.fullmatch(value) is None:
        raise ValueError("Invalid Broker model binding name")
    return value


def resource_options(value):
    if not isinstance(value, dict) or not value.keys() <= RESOURCE_ENV.keys():
        raise ValueError("Container resources accept memory_mib, cpus and pids")
    for key, limit in value.items():
        if key == "cpus":
            number(limit, key)
            if limit < 0.001 or limit > 1_000_000:
                raise ValueError("cpus must be between 0.001 and 1000000")
        else:
            integer(limit, key, 6 if key == "memory_mib" else 1)
            if limit > (1 << 31) - 1:
                raise ValueError(f"{key} exceeds the supported integer range")
    return dict(value)


def deployment_resources(overrides=None):
    limits = dict(RESOURCE_DEFAULTS)
    if overrides is not None:
        limits.update(resource_options(overrides))
    for key, name in RESOURCE_ENV.items():
        if name in os.environ:
            limits[key] = float(os.environ[name]) if key == "cpus" else int(os.environ[name])
    return resource_options(limits)


def effective_resources(requested, limits):
    effective = {key: min(default, limits[key]) for key, default in RESOURCE_DEFAULTS.items()}
    if "cpus" in limits:
        effective["cpus"] = limits["cpus"]
    for key, value in resource_options(requested).items():
        if key in limits and value > limits[key]:
            raise ValueError(f"Requested {key}={value} exceeds Broker limit {limits[key]}")
        effective[key] = value
    return effective


def docker_resources(effective):
    result = dict(Memory=effective["memory_mib"] * 1024**2, PidsLimit=effective["pids"])
    if "cpus" in effective:
        result["NanoCpus"] = math.floor(effective["cpus"] * 1_000_000_000)
    return result


def role_options(value):
    if not isinstance(value, dict) or len(value) > 32:
        raise ValueError("model_roles must map at most 32 names to model options")
    result = {}
    for role, policy in value.items():
        binding_name(role)
        if role in ("default", "primary"):
            raise ValueError("Use a distinct name for a model sub-role")
        allowed = {"reasoning_effort", "max_tokens", "max_calls", "model_request_timeout", "upstream", "temperature"}
        if not isinstance(policy, dict) or not policy.keys() <= allowed:
            raise ValueError("Invalid model sub-role options")
        for key in ("max_tokens", "max_calls"):
            if key in policy:
                integer(policy[key], key, 1)
        if "model_request_timeout" in policy:
            number(policy["model_request_timeout"], "model_request_timeout")
        if "upstream" in policy:
            binding_name(policy["upstream"])
        if "temperature" in policy:
            temperature = number(policy["temperature"], "temperature", inclusive=True)
            if temperature > 2:
                raise ValueError("temperature must be between 0 and 2")
        if "reasoning_effort" in policy and (
            not isinstance(policy["reasoning_effort"], str) or _NAME.fullmatch(policy["reasoning_effort"]) is None
        ):
            raise ValueError("Invalid reasoning_effort")
        result[role] = dict(policy)
    return result


def uses_role_upstreams(roles):
    return any("upstream" in role or "temperature" in role for role in roles.values())


def role_upstreams(roles, upstreams):
    selected = {}
    for role in roles.values():
        if "upstream" not in role:
            continue
        name = role["upstream"]
        if name not in upstreams:
            raise ValueError(f"Broker does not admit model role upstream {name}")
        selected[name] = upstreams[name]
    return selected


def local_role_upstreams(roles):
    if not any("upstream" in role for role in roles.values()):
        return {}
    config_path = os.environ.get("CORSI_BROKER_ROLE_UPSTREAMS_FILE")
    if config_path:
        config = fields(yaml.safe_load(Path(config_path).read_text(encoding="utf-8")), {}, required=("model_bindings",))
        declared = config["model_bindings"]
    else:
        declared = json.loads(os.environ.get("CORSI_BROKER_ROLE_UPSTREAMS", "{}"))
    if not isinstance(declared, dict):
        raise ValueError("Broker role upstreams must map aliases to model configurations")
    selected = {}
    for name, source in role_upstreams(roles, declared).items():
        options = fields(
            source,
            {
                "model_name": None,
                "model_env": None,
                "base_url": None,
                "base_url_env": None,
                "max_tokens": DEFAULT_MODEL_MAX_TOKENS,
            },
            required=("api_key_env",),
        )
        llm = {}
        for key, ref in (("api_key", "api_key_env"), ("base_url", "base_url_env"), ("model_name", "model_env")):
            variable = options[ref]
            literal = options.get(key)
            if (literal is None) == (variable is None):
                raise ValueError(f"Specify exactly one source for {key} in upstream {name}")
            if literal is not None:
                llm[key] = text(literal, key)
                continue
            variable = text(variable, ref)
            if not os.environ.get(variable):
                raise ValueError(f"Set {variable} for Broker model role upstream {name}")
            llm[key] = os.environ[variable]
        endpoint = urlsplit(llm.get("base_url", ""))
        if (
            endpoint.scheme not in ("http", "https")
            or not endpoint.hostname
            or endpoint.hostname
            in {
                "localhost",
                "127.0.0.1",
                "::1",
            }
        ):
            raise ValueError("Broker role upstream requires an HTTP(S) URL reachable from Docker")
        selected[name] = dict(llm, max_tokens=integer(options["max_tokens"], "max_tokens", 1))
    return selected


def artifact_bytes(value, field):
    if isinstance(value, str):
        if not re.fullmatch(r"[0-9]+(?:\s*\*\s*[0-9]+)*", value.strip()):
            raise ValueError(f"{field} requires bytes or a product of positive integers")
        return math.prod(integer(int(part), field, 1) for part in value.split("*"))
    return integer(value, field, 1)


def artifact_options(value):
    if not isinstance(value, dict) or len(value) > MAX_EXECUTION_ARTIFACT_PATHS:
        raise ValueError(f"execution_artifacts accepts up to {MAX_EXECUTION_ARTIFACT_PATHS} paths")
    for path, required in value.items():
        relative_path(path)
        if path == "@logs" or len(path) > 512 or not isinstance(required, bool):
            raise ValueError("Execution artifact paths map to required booleans")
    return dict(value)


def broker_options(config):
    values = {key: config[key] for key in BROKER_OPTIONS if key in config}
    if "container_resources" in values:
        values["container_resources"] = resource_options(values["container_resources"])
    if "gateway_binding" in values:
        binding_name(values["gateway_binding"])
    if "model_request_timeout" in values:
        number(values["model_request_timeout"], "model_request_timeout")
    if "model_roles" in values:
        values["model_roles"] = role_options(values["model_roles"])
    if "execution_artifacts" in values:
        values["execution_artifacts"] = artifact_options(values["execution_artifacts"])
    if "max_artifact_bytes" in values:
        if "execution_artifacts" not in values:
            raise ValueError("max_artifact_bytes requires execution_artifacts")
        values["max_artifact_bytes"] = artifact_bytes(values["max_artifact_bytes"], "max_artifact_bytes")
    return values


def deployment_artifact_limit(override=None):
    raw = os.environ.get("CORSI_BROKER_MAX_ARTIFACT_BYTES")
    if raw is not None:
        return artifact_bytes(raw, "CORSI_BROKER_MAX_ARTIFACT_BYTES")
    return DEFAULT_ARTIFACT_BYTES if override is None else artifact_bytes(override, "max_artifact_bytes")


def deployment_artifact_retention(override=None):
    raw = os.environ.get("CORSI_BROKER_ARTIFACT_RETENTION_SECONDS")
    if raw is not None:
        if not raw.isdecimal():
            raise ValueError("CORSI_BROKER_ARTIFACT_RETENTION_SECONDS requires a positive integer")
        return integer(int(raw), "CORSI_BROKER_ARTIFACT_RETENTION_SECONDS", 1)
    return DEFAULT_ARTIFACT_RETENTION if override is None else integer(override, "artifact_retention_seconds", 1)


def deployment_options(config):
    value = fields(config, dict(resource_limits={}, max_artifact_bytes=None, artifact_retention_seconds=None))
    return dict(
        resource_limits=deployment_resources(value["resource_limits"]),
        max_artifact_bytes=deployment_artifact_limit(value["max_artifact_bytes"]),
        artifact_retention_seconds=deployment_artifact_retention(value["artifact_retention_seconds"]),
    )


_DEFAULTS = load_builtin_defaults("broker")
RESOURCE_DEFAULTS = resource_options(_DEFAULTS["resource_limits"])
DEFAULT_ARTIFACT_BYTES = artifact_bytes(_DEFAULTS["max_artifact_bytes"], "max_artifact_bytes")
DEFAULT_ARTIFACT_RETENTION = integer(_DEFAULTS["artifact_retention_seconds"], "artifact_retention_seconds", 1)
DEFAULT_MODEL_MAX_TOKENS = integer(_DEFAULTS["max_model_tokens"], "max_model_tokens", 1)
DEFAULT_TARGET_MAX_CALLS = integer(_DEFAULTS["max_target_calls"], "max_target_calls", 1)


def effective_artifact_limit(options, limit):
    integer(limit, "Broker max_artifact_bytes", 1)
    requested = integer(options.get("max_artifact_bytes", limit), "max_artifact_bytes", 1)
    if requested > limit:
        raise ValueError(f"Requested max_artifact_bytes={requested} exceeds Broker limit {limit}")
    return requested


class TaskCallBudgetError(ValueError):
    """The selected Task requests a call budget the Broker cannot grant."""


def validate_call_budget(max_turns, max_calls, cap):
    """Validate the task's logical and physical limits against the service limit."""
    for field, requested in (("max_turns", max_turns), ("max_calls", max_calls)):
        if field == "max_turns" and requested is None:
            continue  # Codex exposes a physical limit only.
        if type(requested) is not int or not 0 < requested <= cap:
            raise TaskCallBudgetError(f"Task {field} requested {requested}; Broker allows 1 through {cap}")


def request_options(config):
    return {
        key: config[key]
        for key in BROKER_OPTIONS
        if key != "gateway_binding" and key in config and (key != "model_roles" or config[key])
    }


def normalize_target_requirements(declared):
    """Validate the raw Chat Task contract under the component checker."""
    if declared is None:
        return None
    defaults = dict(
        capabilities=[], model_env="MODEL_NAME", api_key_env="OPENAI_API_KEY", base_url_env="OPENAI_BASE_URL"
    )
    if isinstance(declared, dict):
        defaults.update({key: None for key in BROKER_OPTIONS if key != "gateway_binding" and key in declared})
    options = fields(declared, defaults, required=("container_image", "gateway_binding", "max_calls"))
    for key in ("container_image", "model_env", "api_key_env", "base_url_env"):
        text(options[key], key)
    integer(options["max_calls"], "max_calls", 1)
    capabilities = options["capabilities"]
    if not isinstance(capabilities, list):
        raise ValueError("Target Broker capabilities must be a list")
    options["capabilities"] = sorted({binding_name(name) for name in capabilities})
    unsupported = set(options["capabilities"]) - EXTERNAL_TASK_CAPABILITIES
    if unsupported:
        raise ValueError(f"Unsupported external Chat Task capabilities: {', '.join(sorted(unsupported))}")
    options.update(broker_options(options))
    return options


def model_timeout_limit(default):
    raw = os.environ.get("CORSI_BROKER_MAX_MODEL_REQUEST_TIMEOUT")
    return number(float(raw), "CORSI_BROKER_MAX_MODEL_REQUEST_TIMEOUT") if raw is not None else default


def effective_model_options(options, policy, *, max_calls, max_tokens):
    """Select only admitted roles and enforce the deployment timeout and budgets."""
    limit = policy.get("model_request_timeout_limit", policy["timeout"])
    timeout = options.get("model_request_timeout")
    if timeout is not None and timeout > limit:
        raise ValueError(f"Requested model_request_timeout={timeout} exceeds Broker limit {limit}")
    declared = policy.get("model_roles", {})
    roles = options.get("model_roles", {})
    upstreams = role_upstreams(roles, policy.get("role_upstreams", {}))
    selected = {}
    for name, role in roles.items():
        if declared.get(name) != role:
            raise ValueError(f"Broker does not admit the requested model role {name}")
        if role.get("model_request_timeout", limit) > limit:
            raise ValueError(f"Model role {name} timeout exceeds Broker limit {limit}")
        if role.get("max_calls", max_calls) > max_calls:
            raise ValueError(f"Model role {name} max_calls exceeds shared limit {max_calls}")
        upstream = upstreams.get(role.get("upstream"))
        token_limit = min(max_tokens, upstream["max_tokens"]) if upstream is not None else max_tokens
        if role.get("max_tokens", token_limit) > token_limit:
            raise ValueError(f"Model role {name} max_tokens exceeds limit {token_limit}")
        selected[name] = role
    return timeout, selected
