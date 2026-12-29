# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Configuration normalization and implementation identity for Agent workspace execution."""

from __future__ import annotations

import hashlib
import importlib
import inspect
from pathlib import Path

from corsi.adapters.worker.agentic import cli as agentic_cli
from corsi.contracts.models import validate_relative_path
from corsi.substrate.configuration import ConfigurationError, fields, integer, number, text

DEFAULT_OBJECTIVE = (
    "Preserve existing behavior and public interfaces; improve the current artifact using "
    "the task, "
    "diagnosis and prior experience."
)

_DIRECT_ACP_ONLY_BACKENDS = frozenset(("claude", "dsh", "jiuwenswarm"))


def _owner_uid(owner):
    uid = getattr(owner, "workspace_uid", None)
    return uid if uid is not None else getattr(owner, "private_uid", None)


def service_factory(reference):
    factory = importlib.import_module(reference["module"])
    for name in reference["name"].split("."):
        factory = getattr(factory, name)
    if not callable(factory):
        raise ValueError("session_service factory must be callable")
    return factory


def implementation_digest(service=None):
    from corsi.adapters.shared import mcp_services
    from corsi.adapters.worker import agent as worker_agent
    from corsi.adapters.worker.agentic import native_usage as agentic_native_usage
    from corsi.adapters.worker.agentic import workspace as agentic_workspace
    from corsi.adapters.worker.continuous_session import acp_driver

    operator_dir = Path(__file__).parent
    files = (
        operator_dir / "_agent_workspace.py",
        Path(__file__),
        operator_dir / "_agent_workspace_prompt.py",
        operator_dir / "_agent_workspace_acp.py",
        operator_dir / "optimize" / "agentic_mutator.py",
        operator_dir / "diagnose" / "agentic_diagnoser.py",
        Path(worker_agent.__file__),
        Path(mcp_services.__file__),
        Path(acp_driver.__file__),
        Path(agentic_cli.__file__),
        Path(agentic_workspace.__file__),
        Path(agentic_workspace.__file__).with_name("attempts.py"),
        Path(agentic_native_usage.__file__),
        Path(agentic_cli.__file__).with_name("benchmark_tools.py"),
        Path(agentic_cli.__file__).with_name("tool_relay.py"),
        Path(agentic_cli.__file__).with_name("workswarm_tools.py"),
        Path(agentic_cli.__file__).parents[1] / "isolated/cli.py",
    )
    digest = hashlib.sha256()
    for path in files:
        digest.update(path.read_bytes())
    if service is not None:
        factory = service_factory(service)
        digest.update(Path(inspect.getfile(factory)).read_bytes())
        for path in getattr(factory, "implementation_files", lambda: ())():
            digest.update(Path(path).read_bytes())
    return digest.hexdigest()


def normalize_agent_workspace_config(config):
    result = fields(
        config,
        dict(
            objective=DEFAULT_OBJECTIVE,
            agent={},
            timeout=1200,
            max_product_bytes=67108864,
            max_log_bytes=1048576,
            implementation_digest="",
            sandbox={"profile": "process"},
            session_service=None,
            benchmark_measurement=False,
            benchmark_tools=[],
            delivery_policy="strict",
            checkpoint_bytes=67108864,
            ignore_untracked_runtime_paths=False,
        ),
    )
    text(result["objective"], "objective")
    if result["delivery_policy"] not in ("strict", "platform"):
        raise ValueError("delivery_policy must be strict or platform")
    integer(result["checkpoint_bytes"], "checkpoint_bytes", 1)
    if not isinstance(result["benchmark_measurement"], bool):
        raise ValueError("benchmark_measurement requires boolean")
    if not isinstance(result["ignore_untracked_runtime_paths"], bool):
        raise ValueError("ignore_untracked_runtime_paths requires boolean")
    number(result["timeout"], "timeout")
    for key in ("max_product_bytes", "max_log_bytes"):
        integer(result[key], key, 1)
    agent = agentic_cli.normalize_agent(result["agent"])
    from corsi.substrate.sandbox.options import BROKER_OPTIONS, broker_options

    raw_sandbox = result["sandbox"]
    if not isinstance(raw_sandbox, dict):
        raise ValueError("Expected sandbox options mapping")
    policy = broker_options(raw_sandbox)
    if "execution_artifacts" in policy:
        raise ValueError("Configure execution_artifacts on a managed Target")
    if "gateway_binding" in policy:
        raise ValueError("Agentic sandbox uses gateway_ref for its model binding")
    sandbox = fields(
        {key: value for key, value in raw_sandbox.items() if key not in BROKER_OPTIONS},
        {"profile": "process", "image": None, "gateway_ref": None},
    )
    if sandbox["profile"] not in ("process", "container"):
        raise ValueError("sandbox.profile must be process or container; restricted is not enabled")
    if sandbox["profile"] == "container":
        text(sandbox["image"], "sandbox.image")
        text(sandbox["gateway_ref"], "sandbox.gateway_ref")
        sandbox.update(policy)
    elif sandbox["image"] is not None or sandbox["gateway_ref"] is not None or policy:
        raise ValueError("Process profile does not accept container configuration")
    result["sandbox"] = sandbox
    result["agent"] = agent
    names = result["benchmark_tools"]
    if not isinstance(names, list) or any(not isinstance(name, str) or not name.isidentifier() for name in names):
        raise ValueError("benchmark_tools requires a list of tool identifiers")
    if len(set(names)) != len(names):
        raise ValueError("Duplicate benchmark_tools")
    if names and (
        sandbox["profile"] != "process"
        or agent["backend"] not in (agentic_cli.NATIVE_TOOL_BACKENDS | agentic_cli.ACP_BACKENDS)
    ):
        raise ValueError("The selected Agent backend and sandbox do not support Benchmark tools")
    if names and result["session_service"] is not None and agent["backend"] != "jiuwenswarm_isolated":
        raise ValueError("Choose either session_service or benchmark_tools")
    reference = result["session_service"]
    if reference is not None:
        reference = fields(reference, {"config": {}}, ("module", "name"))
        for key in ("module", "name"):
            if not isinstance(reference[key], str) or not all(p.isidentifier() for p in reference[key].split(".")):
                raise ValueError("session_service requires a trusted module/name reference")
        if not isinstance(reference["config"], dict):
            raise ValueError("session_service.config requires a mapping")
        factory = service_factory(reference)
        inspect.signature(factory).bind(None, None, None, None, reference["config"], timeout=1, max_bytes=1, uid=None)
        result["session_service"] = reference
    identity = implementation_digest(reference)
    if result["implementation_digest"] and result["implementation_digest"] != identity:
        raise ValueError("Agentic Mutator implementation changed; start a new run")
    result["implementation_digest"] = identity
    return result


def normalize_instruction_object(value):
    try:
        result = fields(value, {}, ("kind", "paths"))
    except ConfigurationError as error:
        raise ConfigurationError(
            ".".join(filter(None, ("optimization_object", error.path))), error.reason
        ) from error
    if result["kind"] != "instruction":
        raise ConfigurationError("optimization_object.kind", "Expected instruction")
    if not isinstance(result["paths"], list) or len(result["paths"]) != 1:
        raise ConfigurationError(
            "optimization_object.paths", "Expected exactly one instruction file"
        )
    try:
        validate_relative_path(result["paths"][0])
    except ValueError as error:
        raise ConfigurationError("optimization_object.paths", str(error)) from error
    return result
