# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Minimal runtime self-check; temporary evidence survives uncertain cleanup."""

import hashlib
import os
import platform
import shutil
import sys
import tempfile
import time
from pathlib import Path

from corsi.contracts.evaluation import ExecutionUncertain
from corsi.harness.registry import HARNESSES, load_managed_environment
from corsi.kernel.dispatch.broker_env import NATIVE_TYPES, WORKER_TYPE, container_sessions
from corsi.kernel.dispatch.worker import ProcessExecutor
from corsi.substrate.configuration import active_reference
from corsi.substrate.diagnostics import check, host_checks, nodes
from corsi.substrate.execution.supervisor import read
from corsi.substrate.process.process_scope import ProcessProbe

SCOPE_TIMEOUT = 5
CLEANUP_TIMEOUT = 5


class ScopeCheck:
    @staticmethod
    def wait(started):
        Path(started).touch()
        time.sleep(60)


def scope_self_check(*, cancelled=lambda: False):
    if cancelled():
        raise InterruptedError("Preflight cancelled before process launch")

    if os.name == "nt" or not (3, 11) <= sys.version_info[:2] < (3, 14):
        raise RuntimeError("Runtime requires Linux/macOS/WSL2 and Python >=3.11,<3.14")
    probe = ProcessProbe()
    root = Path(tempfile.mkdtemp(prefix="corsi-scope-"))
    executor = ProcessExecutor(root)
    observed = []
    started = root / "worker-started"

    def stop_after_observation():
        if cancelled():
            return True
        owners = list(root.glob("*/owner.json"))
        if owners and started.exists():
            row = read(owners[0])
            sample = probe.observe({row["pid"]})
            if sample["complete"] and any(not p["zombie"] for p in sample["members"]):
                observed.append(sample)
                return True
        return False

    try:
        executor.execute(
            "self-check",
            dict(module=__name__, name="ScopeCheck"),
            "wait",
            [str(started)],
            timeout=SCOPE_TIMEOUT,
            cancelled=stop_after_observation,
        )
        executor.reconcile()
        if not observed and not cancelled():
            raise ExecutionUncertain("Self-check did not observe its live process range")
        evidence = dict(
            backend=probe.backend,
            observed_live=True,
            terminated=True,
            reaped=True,
        )
        if cancelled():
            raise InterruptedError("Preflight cancelled; scope termination confirmed")
    except ExecutionUncertain:
        raise ExecutionUncertain(f"Self-check termination unconfirmed; evidence: {root}") from None
    except BaseException:
        executor.reconcile()
        shutil.rmtree(root)
        raise
    else:
        shutil.rmtree(root)
        return evidence


def input_resource_checks(config, resources, *, generated=(), resume=False):
    """Inspect only declared inputs; generated paths come from the preparation plan."""
    if resume:
        return [
            check(
                "input.resources",
                "skip",
                "Resume uses frozen prepared resources; original inputs are not rechecked",
                required=False,
            )
        ]
    groups = dict(resources or {})
    source = config.get("target", {}).get("source")
    if source is not None:
        groups["target"] = [dict(field="source", path=source, kind="directory")]
    context = config.get("target", {}).get("context")
    if context is not None:
        groups.setdefault("target", []).append(dict(field="context", path=context, kind="directory"))
    results = []
    if resources is None:
        results.append(
            check(
                "input.resources",
                "skip",
                "Component input resources have not been declared or checked",
                required=False,
                remediation="Use --components to collect supported declarations",
            )
        )
    planned = {(item["field"], str(Path(item["path"]).resolve()), item["kind"]) for item in generated}
    for component, items in groups.items():
        if not active_reference(config, component):
            continue
        if items is None:
            results.append(
                check(
                    "input.resources",
                    "skip",
                    f"{component}: component does not declare input resources",
                    required=False,
                    evidence=dict(component=component),
                    remediation="Implement input_resources(config) for resource preflight",
                )
            )
            continue
        failures, checked, deferred = [], [], []
        for item in items:
            field = component + ("." if component == "target" else ".config.") + item["field"]
            path = Path(item["path"])
            identity = (field, str(path.resolve()), item["kind"])
            if identity in planned:
                deferred.append(field)
                continue
            reason = None
            try:
                if not path.exists():
                    reason = "Required input does not exist"
                elif item["kind"] == "file" and not path.is_file():
                    reason = "Expected a regular file"
                elif item["kind"] == "directory" and not path.is_dir():
                    reason = "Expected a directory"
                elif not os.access(path, os.R_OK | (os.X_OK if item["kind"] == "directory" else 0)):
                    reason = "Required input is not readable or accessible"
            except OSError:
                reason = "Unable to inspect required input"
            if reason:
                failures.append(dict(field=field, kind=item["kind"], reason=reason))
            else:
                checked.append(field)
        status = "fail" if failures else "skip" if deferred and not checked else "pass"
        results.append(
            check(
                "input.resources",
                status,
                "; ".join(f"{item['field']}: {item['reason']}" for item in failures)
                if failures
                else f"{component}: inputs will be checked after preparation"
                if status == "skip"
                else f"{component}: declared existing inputs checked",
                required=bool(failures or checked),
                evidence=dict(component=component, checked=checked, deferred=deferred, failures=failures),
                remediation="Correct the declared input resources" if failures else "",
            )
        )
    return results


def environment_checks(
    config,
    *,
    run_dir=None,
    resume=False,
    planned=False,
    offline=False,
    dataset_cache=None,
    data_plan=None,
    base_dir=None,
    include_host=True,
    input_resources=None,
    generated_resources=(),
):
    results = host_checks() if include_host else []
    variables, backends, images, runtimes = set(), set(), set(), []
    local_images, process_backends = set(), set()
    from corsi.adapters.worker.client import AgentClient

    broker_backends = {name for name, entry in HARNESSES.items() if entry.container_entry}
    # Only these known native adapters define backend/path fields. Arbitrary
    # plugin config dictionaries may use the same names for non-path values.
    native_configs = {}
    for path, item in nodes(config):
        module, name = item.get("module"), item.get("name")
        if not isinstance(module, str) or not isinstance(name, str):
            continue
        if (module, name) in NATIVE_TYPES:
            native_configs[path + ".config"] = (module, name)
    session_drivers = set()
    for role, session_container in container_sessions(config):
        session_drivers.add(f"orchestrator.operators.{role}.config.session.driver")
        session_image = session_container["sandbox"].get("image")
        if isinstance(session_image, str):
            images.add(session_image)
    for path, item in nodes(config):
        if not active_reference(config, path):
            continue
        if path in session_drivers:
            continue  # Provider credentials belong to the Broker gateway.
        if native_configs.get(path) == WORKER_TYPE:
            try:
                item = AgentClient.normalize_config(item, base_dir=base_dir or Path.cwd())
            except (TypeError, ValueError):
                continue  # Component checks and Broker readiness report invalid options.
        for key, value in item.items():
            if key in ("api_key_env", "base_url_env", "model_env") and isinstance(value, str):
                if path in native_configs and item.get("backend") in broker_backends:
                    if item.get("container_image") and key != "model_env":
                        continue  # Provider credentials belong to the Broker gateway.
                variables.add(value)
        if path not in native_configs:
            continue
        backend = item.get("backend")
        if isinstance(backend, str):
            backends.add(backend)
        broker_task = backend in broker_backends and bool(item.get("container_image"))
        if isinstance(item.get("container_image"), str):
            images.add(item["container_image"])
            if item.get("backend") not in broker_backends:
                local_images.add(item["container_image"])
        if not broker_task:
            process_backends.add(backend)
            for key in ("python_executable", "source_dir", "environment"):
                if isinstance(item.get(key), str) and item[key]:
                    runtimes.append((backend, key, Path(item[key])))
    missing = sorted(v for v in variables if not os.environ.get(v))
    results.append(
        check(
            "model.credentials",
            "fail" if missing else "pass" if variables else "skip",
            "Required environment variables are missing"
            if missing
            else "Credential references checked; no model request",
            required=bool(variables),
            remediation="Set the listed environment variables",
            evidence={v: bool(os.environ.get(v)) for v in sorted(variables)},
        )
    )
    bad_runtime = [
        key
        for _, key, path in runtimes
        if not path.exists() or (key == "python_executable" and not os.access(path, os.X_OK))
    ]
    if "liteagent" in backends:
        resources = Path(__file__).resolve().parents[2] / "harness/liteagent"
        for name in ("resources/runtime/agent.py", "resources/agent.yaml", "resources.yaml"):
            if not (resources / name).is_file():
                bad_runtime.append(f"liteagent/{name}")
    if "jiuwenswarm" in process_backends:
        if sys.platform != "linux" or platform.machine() != "x86_64":
            bad_runtime.append("jiuwenswarm requires Linux x86_64")
    for backend, kind, directory in runtimes:
        if kind == "environment":
            try:
                load_managed_environment(backend, directory)
            except (OSError, ValueError):
                bad_runtime.append("managed backend metadata")
    results.append(
        check(
            "agent.backend",
            "fail" if bad_runtime else "pass" if backends else "skip",
            "Required backend paths are missing"
            if bad_runtime
            else "Selected backend paths checked without executing programs",
            required=bool(backends),
            evidence=dict(backends=sorted(backends), missing=bad_runtime),
            remediation="Prepare the selected backend environment",
        )
    )
    results.append(
        check(
            "container.runtime",
            "fail" if local_images and not shutil.which("docker") else "warn" if images else "skip",
            (
                "Local container availability requires explicit --deep"
                if local_images
                else "Broker connection and image availability are not verified"
            )
            if images
            else "No container selected",
            required=bool(images),
            evidence=dict(images=sorted(images)),
            remediation="Prepare the local Docker image; use --deep explicitly"
            if local_images
            else "Verify the configured Broker and its gateway/image allowlists",
        )
    )
    missing_inputs = []
    results.extend(input_resource_checks(config, input_resources, generated=generated_resources, resume=resume))
    if planned and (data_plan or {}).get("kind") in ("qa_splits", "local_manifest"):
        status, reason = "pass", "Local dataset inputs verified during planning"
    elif planned:
        cache = (
            Path(dataset_cache)
            if dataset_cache
            else Path.home() / ".cache/corsi" / (data_plan or {}).get("benchmark", "unknown")
        )
        source = data_plan or {}
        raw = cache / source.get("cache_key", "")
        missing, invalid = [], []
        for name, entry in source.get("files", {}).items():
            path = raw / name
            if Path(name).name != name or path.is_symlink() or raw.is_symlink():
                invalid.append(name)
            elif not path.is_file():
                missing.append(name)
            else:
                try:
                    if hashlib.sha256(path.read_bytes()).hexdigest() != entry["sha256"]:
                        invalid.append(name)
                except OSError:
                    invalid.append(name)
        status = (
            "fail" if invalid or (offline and (missing or not source)) else "warn" if missing or not source else "pass"
        )
        reason = "Planned dataset cache checked against source manifest"
        missing_inputs = missing + invalid
    else:
        status, reason = (
            "skip",
            "No Experiment source-cache plan; declared inputs are checked separately",
        )
    results.append(
        check(
            "data.cache",
            status,
            reason,
            required=planned,
            evidence=dict(missing=missing_inputs),
            remediation="Prepare the selected dataset cache or correct input paths",
        )
    )
    budget = config.get("loop", {}).get("budget", {})
    try:
        from corsi.substrate.metering.pricing import PriceCatalog

        catalog = PriceCatalog(budget.get("price_file"))
        catalog.get(("", ""))
        price_missing = []
        identities = set()
        for path, item in nodes(config):
            if not active_reference(config, path):
                continue
            if item.get("provider") and item.get("model_name"):
                client = item.get("client", {}).get("config", {})
                model = os.environ.get(client["model_env"]) if client.get("model_env") else item["model_name"]
                if model:
                    identities.add((item["provider"], model))
            elif item.get("provider") and item.get("model_env") and os.environ.get(item["model_env"]):
                identities.add((item["provider"], os.environ[item["model_env"]]))
        for provider, model in sorted(identities):
            if catalog.get((provider, model)) is None:
                price_missing.append(model)
        status = "warn" if price_missing else "pass"
        results.append(
            check(
                "model.prices",
                status,
                "Price data checked",
                evidence=dict(missing_models=price_missing),
                remediation="Supply pricing for models used by a cost budget",
            )
        )
    except Exception as exc:
        results.append(
            check(
                "model.prices",
                "fail",
                f"Price data unavailable at {catalog.path} ({type(exc).__name__})",
                remediation="Correct the configured price file",
            )
        )
    path = Path(run_dir).absolute() if run_dir is not None else None
    if path is None:
        results.append(check("run.directory", "skip", "No destination supplied", required=False))
    else:
        parent = path
        while not parent.exists() and parent != parent.parent:
            parent = parent.parent
        try:
            conflict = path.exists() and (not path.is_dir() or (not resume and any(path.iterdir())))
        except OSError:
            conflict = True
        invalid = conflict or not os.access(parent, os.W_OK | os.X_OK) or (resume and not path.is_dir())
        results.append(
            check(
                "run.directory",
                "fail" if invalid else "pass",
                "Directory conflicts or is unavailable"
                if invalid
                else "Directory preconditions checked without writing",
                remediation="Choose an empty writable destination or the original managed run",
            )
        )
    if not planned and not resume:
        source = config.get("target", {}).get("source")
        if source and not Path(source).is_dir():
            results.append(
                check(
                    "config.data",
                    "fail",
                    "Target source directory does not exist",
                    kind="configuration",
                    remediation="Provide the existing source directory",
                )
            )
    return results
