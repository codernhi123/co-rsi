# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared execution entry; process is trusted execution, not a security boundary."""

import asyncio
import base64
import math
import time
import uuid
from collections.abc import Mapping
from contextlib import ExitStack
from pathlib import Path

from .backends import (
    BackendCapacity as BackendCapacity,
)
from .backends import (
    BackendRegistry as BackendRegistry,
)
from .backends import (
    CapacityProbeCapable as CapacityProbeCapable,
)
from .backends import (
    ImageBuildCapable as ImageBuildCapable,
)
from .backends import (
    MountSpec as MountSpec,
)
from .backends import (
    SandboxSpec,
    SandboxUnavailableError,
    create_backend,
    isolation_level_for_backend,
    resolve_backend,
)
from .backends import (
    SnapshotCapable as SnapshotCapable,
)
from .backends import (
    VaultReachability as VaultReachability,
)
from .client import BrokerClient as BrokerClient
from .client import SandboxError as SandboxError
from .control import (
    AdmissionController as AdmissionController,
)
from .control import (
    AdmissionRegistry as AdmissionRegistry,
)
from .control import (
    AgentRuntimeSpec as AgentRuntimeSpec,
)
from .control import (
    ExecutionLedger as ExecutionLedger,
)
from .control import (
    HostMailbox as HostMailbox,
)
from .control import (
    LedgerStore as LedgerStore,
)
from .control import (
    LocalDirectAdmission as LocalDirectAdmission,
)
from .control import (
    PlacementTicket as PlacementTicket,
)
from .control import (
    SandboxRunner as SandboxRunner,
)
from .control import (
    SandboxRunOutcome as SandboxRunOutcome,
)
from .control import (
    SandboxRunRequest as SandboxRunRequest,
)
from .control import (
    active_sandbox_session,
)
from .control import (
    create_admission as create_admission,
)
from .control import (
    register_admission as register_admission,
)
from .control import (
    registered_admissions as registered_admissions,
)
from .egress import (
    EgressLease as EgressLease,
)
from .egress import (
    EgressProxyServer,
    SecretBinding,
)
from .egress import (
    EgressVaultServer as EgressVaultServer,
)
from .egress import (
    MeteringReceipt as MeteringReceipt,
)
from .egress.metering import LeaseProvider as LeaseProvider
from .payload import decode_files, extract_tar_to_bytes_map, pack_relative_tar, relative_path


def _enforce_policy_guard(policy_guard, request):
    if policy_guard is None:
        return
    from corsi.substrate.storage.policy_guard import PolicyDecision, ToolInvocation

    invocation = ToolInvocation(
        tool_name="sandbox_exec",
        command=request["argv"],
        target_paths=tuple(request.get("result_paths", ())),
    )
    if policy_guard.evaluate(invocation) == PolicyDecision.DENY:
        raise PermissionError("Blocked by PolicyGuard")


def _validate_local_request(request):
    if any(not isinstance(request.get(key), str) or not request[key] for key in ("run_id", "task_id")):
        raise ValueError("Sandbox run and task identities are required")
    error = "Invalid process sandbox request"
    execution_id = request.get("execution_id")
    if not isinstance(execution_id, str) or not execution_id:
        raise ValueError(error)
    deadline = request.get("deadline")
    if type(deadline) not in (int, float) or not math.isfinite(deadline):
        raise ValueError(error)
    argv = request.get("argv")
    if not isinstance(argv, list) or not argv:
        raise ValueError(error)
    if any(not isinstance(value, str) or "\x00" in value for value in argv):
        raise ValueError(error)
    decoded_files = decode_files(request["files"])
    if not isinstance(request["result_paths"], list):
        raise ValueError("Invalid sandbox result paths")
    for path in request["result_paths"]:
        relative_path(path)
    return decoded_files


def _require_non_empty_str(mapping, field):
    value = mapping.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"egress_bindings entry missing or invalid {field!r}")
    return value


def _validate_port(value, context):
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        raise ValueError(f"{context} must be an int in 1..65535")
    return value


def _coerce_egress_binding(entry):
    if isinstance(entry, SecretBinding):
        return entry
    if not isinstance(entry, Mapping):
        raise ValueError("egress_bindings entries must be SecretBinding or mapping")
    secret_id = _require_non_empty_str(entry, "secret_id")
    lower_fqdn = _require_non_empty_str(entry, "lower_fqdn")
    inject_target = _require_non_empty_str(entry, "inject_target")
    secret_value = _require_non_empty_str(entry, "secret_value")
    if "scheme_port" in entry and entry["scheme_port"] is not None:
        raw_sp = entry["scheme_port"]
        if not isinstance(raw_sp, (list, tuple)) or len(raw_sp) != 2:
            raise ValueError("egress_bindings entry 'scheme_port' must be a 2-element (scheme, port) sequence")
        scheme, raw_port = raw_sp[0], raw_sp[1]
        if not isinstance(scheme, str) or not scheme.strip():
            raise ValueError("egress_bindings entry 'scheme_port' scheme must be a non-empty string")
        scheme_port = (scheme.strip(), _validate_port(raw_port, "egress_bindings entry 'scheme_port' port"))
    else:
        scheme = entry.get("scheme", "https")
        if not isinstance(scheme, str) or not scheme.strip():
            raise ValueError("egress_bindings entry 'scheme' must be a non-empty string")
        scheme = scheme.strip()
        default_port = 443 if scheme == "https" else 80
        raw_port = entry.get("port", default_port)
        scheme_port = (scheme, _validate_port(raw_port, "egress_bindings entry 'port'"))
    return SecretBinding(
        secret_id=secret_id,
        lower_fqdn=lower_fqdn,
        scheme_port=scheme_port,
        inject_target=inject_target,
        secret_value=secret_value,
        header_name=str(entry.get("header_name", "Authorization")),
        value_prefix=str(entry.get("value_prefix", "Bearer ")),
        query_param=str(entry.get("query_param", "api_key")),
    )


def _parse_egress_config(request):
    raw_domains = request.get("egress_allowed_domains")
    allowed_domains = []
    if raw_domains is not None:
        if not isinstance(raw_domains, (list, tuple)):
            raise ValueError("egress_allowed_domains must be a list or tuple of non-empty strings")
        for domain in raw_domains:
            if not isinstance(domain, str) or not domain.strip():
                raise ValueError("egress_allowed_domains must be a list or tuple of non-empty strings")
            allowed_domains.append(domain.strip())

    raw_bindings = request.get("egress_bindings")
    bindings = []
    if raw_bindings is not None:
        if not isinstance(raw_bindings, (list, tuple)):
            raise ValueError("egress_bindings must be a list or tuple of SecretBinding or mapping entries")
        for item in raw_bindings:
            bindings.append(_coerce_egress_binding(item))

    return allowed_domains, bindings


async def _execute_restricted(request, decoded_files, backend, cancelled):
    await backend.preflight("os_light")
    if cancelled():
        raise TimeoutError("Sandbox execution cancelled before creation")
    timeout_sec = max(0.05, float(request["deadline"]) - time.time())
    network_mode = request.get("network_mode", "no-network")
    if network_mode not in ("no-network", "egress-gateway"):
        raise SandboxUnavailableError(
            "restricted profile only permits 'no-network' or 'egress-gateway' isolation"
        )
    from corsi.substrate.storage.policy_guard import ExecEnvPolicy

    raw_env = dict(request.get("env_whitelist") or {})
    sanitized_env = ExecEnvPolicy.sanitize_env(
        raw_env,
        extra_allowlist=tuple(raw_env.keys()),
    )
    with ExitStack() as stack:
        proxy = None
        proxy_port = None
        if network_mode == "egress-gateway":
            caps = backend.capabilities()
            if not getattr(caps, "supports_enforced_egress_gateway", False):
                raise SandboxUnavailableError(
                    f"Backend {caps.backend_type!r} cannot kernel-enforce 'egress-gateway'; "
                    "use network_mode='no-network' or the container profile"
                )
            allowed_domains, bindings = _parse_egress_config(request)
            if not allowed_domains and not bindings:
                raise SandboxUnavailableError(
                    "egress-gateway mode requires explicit egress_allowed_domains or egress_bindings"
                )
            proxy = stack.enter_context(
                EgressProxyServer(
                    bindings=bindings,
                    allowed_domains=allowed_domains,
                    allow_loopback_upstream=bool(request.get("egress_allow_loopback", False)),
                )
            )
            proxy_port = proxy.port

        spec = SandboxSpec(
            run_id=request["run_id"],
            execution_id=request["execution_id"],
            role=request.get("role", "candidate"),
            isolation_level="os_light",
            network_mode=network_mode,
            cpu_quota_cores=int(request.get("cpu_quota_cores", 1)),
            memory_limit_bytes=int(request.get("memory_limit_bytes", 512 * 1024 * 1024)),
            env_whitelist=sanitized_env,
            denied_paths=tuple(request.get("denied_paths", ())),
            proxy_port=proxy_port,
        )
        handle_id = await backend.create(spec)
        cleanup_confirmed = False
        try:
            if decoded_files:
                await backend.copy_in(handle_id, pack_relative_tar(decoded_files), ".")
            command_id = request.get("command_id") or uuid.uuid4().hex
            exec_res = await backend.exec(
                handle_id,
                request["argv"],
                command_id=command_id,
                timeout_sec=timeout_sec,
            )
            clean_tar, _ = await backend.copy_out(handle_id, request["result_paths"])
        finally:
            cleanup_confirmed = await backend.destroy(handle_id)

    payload = {
        "status": "timeout" if exec_res.timed_out else "completed",
        "cleanup_confirmed": cleanup_confirmed,
        "backend_type": backend.capabilities().backend_type,
        "isolation_level": "os_light",
        "command_id": exec_res.command_id,
        "result": {
            "exit_code": exec_res.exit_code,
            "stdout": base64.b64encode(exec_res.stdout.encode("utf-8")).decode("ascii"),
            "stderr": base64.b64encode(exec_res.stderr.encode("utf-8")).decode("ascii"),
            "files": {
                name: base64.b64encode(data).decode("ascii")
                for name, data in extract_tar_to_bytes_map(clean_tar).items()
            },
            "timed_out": exec_res.timed_out,
            "duration_ms": exec_res.duration_ms,
        },
    }
    if proxy is not None:
        payload["egress_audit"] = list(proxy.audit_records)
    return payload


def _build_managed_run_request(
    request,
    decoded_files,
    *,
    isolation_level,
    network_mode,
    default_allow_loopback: bool = False,
    default_mounts: tuple = (),
):
    allowed_domains, bindings = (
        _parse_egress_config(request) if network_mode == "egress-gateway" else ([], [])
    )
    return SandboxRunRequest(
        run_id=request["run_id"],
        execution_id=request["execution_id"],
        argv=tuple(request["argv"]),
        role=request.get("role", "candidate"),
        isolation_level=isolation_level,
        network_mode=network_mode,
        deadline_at=float(request["deadline"]),
        cpu_quota_cores=int(request.get("cpu_quota_cores", 1)),
        memory_limit_bytes=int(request.get("memory_limit_bytes", 512 * 1024 * 1024)),
        image=request.get("image"),
        working_dir=str(request.get("working_dir", "/tmp/workspace")),
        mounts=(*default_mounts, *(request.get("mounts") or ())),
        files=decoded_files,
        result_paths=tuple(request.get("result_paths", ())),
        denied_paths=tuple(request.get("denied_paths", ())),
        env_whitelist=dict(request.get("env_whitelist") or {}),
        allowed_domains=allowed_domains,
        secret_bindings=bindings,
        max_calls=int(request.get("max_calls", 11)),
        allow_loopback_upstream=bool(request.get("egress_allow_loopback", default_allow_loopback)),
        wire_api=str(request.get("wire_api", "chat")),
        upstream_base_url=request.get("upstream_base_url"),
        upstream_api_key=request.get("upstream_api_key"),
        upstream_model=request.get("upstream_model"),
    )


def _format_managed_outcome(outcome) -> dict:
    return {
        "status": "timeout" if outcome.exec_result.timed_out else "completed",
        "cleanup_confirmed": outcome.cleanup_confirmed,
        "audit_saved": outcome.audit_saved,
        "backend_type": outcome.backend_type,
        "isolation_level": outcome.isolation_level,
        "command_id": outcome.exec_result.command_id,
        "metering": outcome.metering_receipt.to_dict() if outcome.metering_receipt else None,
        "result": {
            "exit_code": outcome.exec_result.exit_code,
            "stdout": base64.b64encode(outcome.exec_result.stdout.encode("utf-8")).decode("ascii"),
            "stderr": base64.b64encode(outcome.exec_result.stderr.encode("utf-8")).decode("ascii"),
            "files": {
                name: base64.b64encode(data).decode("ascii")
                for name, data in outcome.result_files.items()
            },
            "timed_out": outcome.exec_result.timed_out,
            "duration_ms": outcome.exec_result.duration_ms,
        },
    }


def _execute_managed(request, *, directory=None, cancelled=lambda: False, policy_guard=None):
    decoded_files = _validate_local_request(request)
    _enforce_policy_guard(policy_guard, request)

    session = active_sandbox_session()
    requested_backend = request.get("backend")
    can_reuse_session = (
        session is not None
        and "ledger_path" not in request
        and "backend_options" not in request
        and (requested_backend is None or requested_backend == session.backend_name)
    )
    if can_reuse_session and session is not None:
        cfg = session.config
        backend_name = session.backend_name
        isolation_level = request.get("isolation_level") or (
            cfg.isolation_level if cfg is not None else isolation_level_for_backend(backend_name)
        )
        network_mode = request.get("network_mode") or (cfg.network if cfg is not None else "no-network")
        default_loopback = bool(getattr(cfg, "allow_loopback_model", False))
        run_req = _build_managed_run_request(
            request,
            decoded_files,
            isolation_level=isolation_level,
            network_mode=network_mode,
            default_allow_loopback=default_loopback,
            default_mounts=cfg.dev_mounts() if cfg is not None else (),
        )
        outcome = asyncio.run(session.runner.execute(run_req, cancelled=cancelled))
        return _format_managed_outcome(outcome)

    if not isinstance(requested_backend, str) or not requested_backend.strip():
        raise ValueError("Managed sandbox execution requires explicit 'backend' or active managed_sandbox_session")
    isolation_level = request.get("isolation_level") or isolation_level_for_backend(
        requested_backend, runtime=request.get("runtime")
    )
    backend_options = dict(request.get("backend_options") or {})
    if requested_backend == "docker" and "default_level" not in backend_options:
        backend_options["default_level"] = isolation_level
    backend = create_backend(requested_backend, **backend_options)
    ledger_path = (
        request.get("ledger_path")
        or (str(Path(directory) / "sandbox_ledger.sqlite3") if directory is not None else None)
    )
    if ledger_path is None:
        import tempfile

        tmp_dir = tempfile.TemporaryDirectory(prefix="corsi-ledger-")
        ledger_path = str(Path(tmp_dir.name) / "sandbox_ledger.sqlite3")
    else:
        tmp_dir = None

    async def _run_async():
        ledger = ExecutionLedger(ledger_path)
        try:
            network_mode = request.get("network_mode", "no-network")
            reachability = backend.capabilities().effective_vault_reachability
            default_bind = "0.0.0.0" if reachability in ("container_bridge", "external") else "127.0.0.1"
            bind_host = request.get("vault_bind_host") or default_bind
            advertised = request.get("vault_advertised_endpoint")
            vault = (
                EgressVaultServer(host=bind_host, advertised_endpoint=advertised)
                if network_mode == "egress-gateway"
                else None
            )
            if vault is not None:
                vault.start()
            try:
                runner = SandboxRunner(backend, ledger, vault=vault)
                run_req = _build_managed_run_request(
                    request,
                    decoded_files,
                    isolation_level=isolation_level,
                    network_mode=network_mode,
                )
                return await runner.execute(run_req, cancelled=cancelled)
            finally:
                if vault is not None:
                    vault.stop()
        finally:
            ledger.close()
            if tmp_dir is not None:
                tmp_dir.cleanup()

    return _format_managed_outcome(asyncio.run(_run_async()))


def execute(request, *, directory=None, client=None, cancelled=lambda: False, policy_guard=None):
    """Dispatch one fixed-deadline execution without implicit profile fallback."""
    profile = request.get("profile")
    if profile == "managed" or (profile is None and "backend" in request):
        return _execute_managed(request, directory=directory, cancelled=cancelled, policy_guard=policy_guard)
    if profile == "restricted":
        decoded_files = _validate_local_request(request)
        _enforce_policy_guard(policy_guard, request)
        if time.time() >= request["deadline"]:
            raise TimeoutError("Sandbox deadline reached before execution")
        backend = resolve_backend("os_light", platform=request.get("platform"))
        return asyncio.run(_execute_restricted(request, decoded_files, backend, cancelled))
    if profile == "container":
        if client is None:
            from .client import client_from_environment

            client = client_from_environment()
        return client.execute(request, cancelled=cancelled)
    if profile != "process" or directory is None:
        raise ValueError("Process sandbox requires an explicit evidence directory")
    _validate_local_request(request)
    _enforce_policy_guard(policy_guard, request)
    from .process import execute as process_execute

    return process_execute(request, directory, cancelled)
