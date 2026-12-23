# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Select the Broker needed by active Recipe components."""

import json
import os
from contextlib import ExitStack, contextmanager
from pathlib import Path

from corsi.kernel.dispatch.broker_env import (
    _ARTIFACT_STORES,
    _CONNECTION_POLICY,
    BROKER_ENV,
    check_external_budgets,
    external_client,
    local_request,
    model_call_cap,
    requirements,
)
from corsi.kernel.dispatch.broker_env import (
    _MODEL_CALL_CAP as _MODEL_CALL_CAP,
)
from corsi.kernel.dispatch.broker_env import (
    NATIVE_OPTIMIZE as NATIVE_OPTIMIZE,
)
from corsi.kernel.dispatch.broker_env import (
    NATIVE_TYPES as NATIVE_TYPES,
)
from corsi.kernel.dispatch.broker_env import (
    WORKER_TYPE as WORKER_TYPE,
)
from corsi.kernel.dispatch.broker_env import (
    check_task_budget as check_task_budget,
)
from corsi.kernel.dispatch.broker_env import (
    container_sessions as container_sessions,
)
from corsi.kernel.dispatch.broker_env import (
    gateway_policy as gateway_policy,
)
from corsi.kernel.dispatch.broker_env import (
    hotfix_environment as hotfix_environment,
)
from corsi.kernel.dispatch.broker_env import (
    required_capabilities as required_capabilities,
)
from corsi.kernel.dispatch.broker_env import (
    validate_artifact_stores as validate_artifact_stores,
)
from corsi.substrate.diagnostics import check


@contextmanager
def experiment_environment(config, root, dataset_cache):
    with model_call_cap(config.get("broker", {}).get("max_calls")):
        with experiment_artifact_stores(config, root, dataset_cache):
            yield


def artifact_store_paths(config, dataset_cache):
    declarations = (config.get("broker") or {}).get("artifact_stores", {})
    if not declarations:
        return {}
    from corsi.adapters.benchmark.binding import experiment_name

    name = experiment_name(config["evaluation"]["benchmark"])
    cache = Path(dataset_cache or Path.home() / ".cache/corsi" / name)
    resolved = {}
    for name, declaration in declarations.items():
        if "target_source" in declaration:
            source = (config["target"].get("runtime") or {}).get("source_environment")
            if not source:
                raise ValueError(f"Configure target.runtime.source_environment for {name}")
            directory = Path(source) / declaration["target_source"]
        else:
            from corsi.substrate.process.environment import environment_value

            directory = Path(environment_value(name) or cache / declaration["dataset_cache"])
        resolved[name] = str(directory.resolve())
    return resolved


@contextmanager
def experiment_artifact_stores(config, root, dataset_cache):
    """Use the same storage directory for dataset preparation and local Broker Tasks."""
    declarations = (config.get("broker") or {}).get("artifact_stores", {})
    if not declarations:
        yield
        return
    from corsi.report.publication import publish
    from corsi.substrate.process.environment import bind_environment, environment_value
    from corsi.substrate.sandbox.git_workspace import LEGACY_WORKSPACE_STORE, WORKSPACE_STORE
    from corsi.substrate.storage._archive_storage import ensure_directory, read_regular

    receipt = "reports/artifact-stores.json"
    if (root / receipt).is_file():
        resolved = json.loads(read_regular(root, receipt))
        if set(resolved) != set(declarations):
            raise ValueError("Frozen artifact store declarations differ from the experiment")
    else:
        resolved = artifact_store_paths(config, dataset_cache)
        for name, declaration in declarations.items():
            directory = Path(resolved[name])
            if "dataset_cache" in declaration:
                ensure_directory(directory)
            elif not directory.is_dir():
                raise ValueError(f"Prepare the declared artifact store for {name}")
        publish(root, receipt, json.dumps(resolved, indent=2))
    workspace_names = {WORKSPACE_STORE, LEGACY_WORKSPACE_STORE}
    declared_workspaces = workspace_names & resolved.keys()
    shadowed = workspace_names - declared_workspaces if declared_workspaces else set()
    for name, directory in resolved.items():
        previous = environment_value(name)
        if previous is not None and Path(previous).resolve() != Path(directory):
            raise ValueError(f"Restore the recorded {name} before resuming")
        if not Path(directory).is_dir():
            raise ValueError(f"Restore the recorded artifact store for {name}")
    with bind_environment({**dict.fromkeys(shadowed), **resolved}):
        token = _ARTIFACT_STORES.set(resolved)
        try:
            yield
        finally:
            _ARTIFACT_STORES.reset(token)


def readiness(config, *, offline, cancelled, experiment=None, dataset_cache=None):
    try:
        selected = list(requirements(config))
        if not selected:
            return []
        client = external_client()
        if client:
            check_external_budgets(client, selected)
            return [
                check(
                    "broker.readiness",
                    "pass",
                    "External Broker authenticated; selected call budgets valid",
                )
            ]
        from corsi.substrate.sandbox.local_broker import prepare

        images, capabilities, policy = local_request(selected)
        stores = artifact_store_paths(experiment or {}, dataset_cache)
        if stores:
            policy["artifact_stores"] = stores
        ready = prepare(images, capabilities, policy, offline=offline, probe=True, cancelled=cancelled)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        return [check("broker.readiness", "fail", "Manual setup required", remediation=str(exc))]
    return [
        check(
            "broker.readiness",
            "pass" if ready else "warn",
            "Shared Broker is ready"
            if ready
            else "CO-RSI will prepare matching images and a Broker on first execution",
        )
    ]


@contextmanager
def connection(config, root, *, offline, cancelled, path="reports/local-broker.json"):
    """Keep revision dispatch under the same connection and offline policy."""
    lifetime = ExitStack()
    token = _CONNECTION_POLICY.set(dict(offline=offline, lifetime=lifetime))
    try:
        with lifetime, _connection(config, root, offline=offline, cancelled=cancelled, path=path):
            yield
    finally:
        _CONNECTION_POLICY.reset(token)


@contextmanager
def _connection(config, root, *, offline, cancelled, path):
    from corsi.report.publication import publish
    from corsi.substrate.storage._archive_storage import read_regular

    selected = list(requirements(config))
    if not selected:
        yield
        return
    pinned = json.loads(read_regular(root, path)) if (root / path).exists() else None
    if pinned is not None and any(os.environ.get(name) for name in BROKER_ENV):
        raise ValueError(
            "Resume requires the recorded local Broker. Unset CORSI_BROKER_URL and CORSI_BROKER_SECRET_FILE."
        )
    client = external_client()
    if client:
        check_external_budgets(client, selected)
        yield
        return

    from corsi.substrate.sandbox.local_broker import prepare

    url, secret, provenance = prepare(
        *local_request(selected),
        pinned=pinned,
        lifetime=_CONNECTION_POLICY.get()["lifetime"],
        offline=offline,
        cancelled=cancelled,
    )
    if pinned is None:
        publish(root, path, json.dumps(provenance, indent=2))
    os.environ.update(zip(BROKER_ENV, (url, str(secret)), strict=True))
    _CONNECTION_POLICY.get()["local_environment"] = tuple(os.environ.get(name) for name in BROKER_ENV)
    try:
        yield
    finally:
        for name in BROKER_ENV:
            os.environ.pop(name, None)
