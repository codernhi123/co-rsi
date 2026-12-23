# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Backend-agnostic sandbox execution orchestrator (control plane)."""

from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from corsi.substrate.sandbox.backends.protocol import (
    ExecResult,
    ExecutionRecord,
    ExecutionRole,
    ExecutionState,
    IsolationLevel,
    MountSpec,
    NetworkMode,
    SandboxBackend,
    SandboxSpec,
)
from corsi.substrate.sandbox.egress.guard import SecretBinding
from corsi.substrate.sandbox.egress.metering import EgressLease, LeaseProvider, MeteringReceipt
from corsi.substrate.sandbox.errors import SandboxError, SandboxUnavailableError
from corsi.substrate.sandbox.payload import (
    extract_tar_to_bytes_map,
    pack_relative_tar,
    relative_path,
    sanitize_copy_out_tar,
)

from .admission import AdmissionController, PlacementTicket, resolve_ticket_backend
from .ledger import LedgerStore
from .mailbox import HostMailbox

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class AgentRuntimeSpec:
    """Declarative runtime specification decoupling Agent definitions from backends."""

    name: str
    image: str | None = None
    wire_api: Literal["chat", "responses", "messages"] = "chat"
    command: tuple[str, ...] = ()
    result_paths: tuple[str, ...] = ()
    needs_mailbox: bool = False


@dataclass(frozen=True)
class SandboxRunRequest:
    """Declarative request passed to SandboxRunner across any SandboxBackend."""

    run_id: str
    execution_id: str
    argv: Sequence[str]
    role: ExecutionRole = "candidate"
    isolation_level: IsolationLevel = "runc"
    network_mode: NetworkMode = "no-network"
    deadline_at: float = 0.0
    cpu_quota_cores: int = 1
    memory_limit_bytes: int = 512 * 1024 * 1024
    pids_limit: int = 512
    image: str | None = None
    working_dir: str = "/tmp/workspace"
    mounts: Sequence[MountSpec] = ()
    files: Mapping[str, bytes] = field(default_factory=dict)
    result_paths: Sequence[str] = ()
    denied_paths: Sequence[str] = ()
    env_whitelist: Mapping[str, str] = field(default_factory=dict)
    allowed_domains: Sequence[str] = ()
    secret_bindings: Sequence[SecretBinding] = ()
    max_calls: int = 11
    role_budgets: Mapping[str, int] = field(default_factory=dict)
    allow_loopback_upstream: bool = False
    wire_api: str = "chat"
    upstream_base_url: str | None = None
    upstream_api_key: str | None = None
    upstream_model: str | None = None
    no_change_timeout_sec: float | None = None


@dataclass(frozen=True)
class SandboxRunOutcome:
    """Bounded execution result, cleanup proof, and metering receipt."""

    run_id: str
    execution_id: str
    backend_type: str
    isolation_level: IsolationLevel
    exec_result: ExecResult
    result_files: dict[str, bytes]
    manifest: dict[str, Any]
    cleanup_confirmed: bool
    metering_receipt: MeteringReceipt | None
    audit_saved: bool
    node_id: str | None = None
    ticket_id: str | None = None


def _build_sandbox_spec(
    request: SandboxRunRequest,
    *,
    isolation_level: IsolationLevel,
    egress_endpoint: str | None = None,
    egress_token: str | None = None,
) -> SandboxSpec:
    return SandboxSpec(
        run_id=request.run_id,
        execution_id=request.execution_id,
        role=request.role,
        isolation_level=isolation_level,
        network_mode=request.network_mode,
        cpu_quota_cores=request.cpu_quota_cores,
        memory_limit_bytes=request.memory_limit_bytes,
        pids_limit=request.pids_limit,
        allowed_domains=request.allowed_domains,
        env_whitelist=request.env_whitelist,
        denied_paths=request.denied_paths,
        image=request.image,
        mounts=request.mounts,
        egress_endpoint=egress_endpoint,
        egress_token=egress_token,
        working_dir=request.working_dir,
        result_paths=tuple(request.result_paths),
    )


def _request_digest(req: SandboxRunRequest) -> str:
    file_hashes = {relative_path(path): hashlib.sha256(data).hexdigest() for path, data in sorted(req.files.items())}
    canonical = {
        "run_id": req.run_id,
        "execution_id": req.execution_id,
        "role": req.role,
        "isolation_level": req.isolation_level,
        "network_mode": req.network_mode,
        "argv": list(req.argv),
        "image": req.image,
        "working_dir": req.working_dir,
        "files": file_hashes,
        "result_paths": [relative_path(p) for p in req.result_paths],
    }
    return hashlib.sha256(json.dumps(canonical, sort_keys=True).encode("utf-8")).hexdigest()


class SandboxRunner:
    """Coordinates admission routing, ledger intent, preflight, egress lease, and verified cleanup."""

    def __init__(
        self,
        backend: SandboxBackend,
        ledger: LedgerStore,
        *,
        vault: LeaseProvider | None = None,
        mailbox: HostMailbox | None = None,
        admission: AdmissionController | None = None,
    ) -> None:
        self._backend = backend
        self._ledger = ledger
        self._vault = vault
        self._mailbox = mailbox
        self._admission = admission

    async def execute(
        self,
        request: SandboxRunRequest,
        *,
        cancelled: Callable[[], bool] = lambda: False,
    ) -> SandboxRunOutcome:
        if not request.argv:
            raise ValueError("SandboxRunRequest.argv must not be empty")
        for path in request.result_paths:
            relative_path(path)
        if request.deadline_at > 0 and time.time() >= request.deadline_at:
            raise TimeoutError("Sandbox deadline reached or cancelled before creation")
        if cancelled():
            raise TimeoutError("Sandbox deadline reached or cancelled before creation")

        if request.network_mode == "egress-gateway" and self._vault is None:
            raise SandboxUnavailableError("egress-gateway mode requires an active EgressVaultServer")

        ticket: PlacementTicket | None = None
        active_backend = self._backend
        handle_id: str | None = None
        cleanup_confirmed = False
        receipt: MeteringReceipt | None = None
        audit_saved = False
        lease: EgressLease | None = None
        exec_res: ExecResult | None = None
        result_files: dict[str, bytes] = {}
        manifest: dict[str, Any] = {"files": []}
        body_completed = False

        try:
            if self._admission is not None:
                queue_timeout = max(0.05, request.deadline_at - time.time()) if request.deadline_at > 0 else None
                probe_spec = _build_sandbox_spec(request, isolation_level=request.isolation_level)
                ticket = await self._admission.acquire(probe_spec, queue_timeout_sec=queue_timeout)

            deadline_at = request.deadline_at if request.deadline_at > 0 else time.time() + 300.0
            if time.time() >= deadline_at or cancelled():
                raise TimeoutError("Sandbox deadline reached or cancelled before creation")

            if ticket is not None:
                active_backend = resolve_ticket_backend(self._backend, ticket)
            effective_level = (
                ticket.isolation_level if ticket is not None and ticket.isolation_level else request.isolation_level
            )
            caps = active_backend.capabilities()
            if any(mount.kind == "bind" for mount in request.mounts) and not caps.supports_host_bind_mounts:
                raise SandboxUnavailableError(
                    f"Backend {caps.backend_type!r} does not support host bind mounts; use copy_in files instead"
                )

            record = ExecutionRecord(
                run_id=request.run_id,
                execution_id=request.execution_id,
                role=request.role,
                request_digest=_request_digest(request),
                deadline_at=deadline_at,
                state=ExecutionState.PREFLIGHT_CHECKING,
                backend_type=caps.backend_type,
                isolation_level=effective_level,
                remote_instance_id=ticket.node_id if ticket is not None else None,
                idempotency_key=ticket.ticket_id if ticket is not None else None,
                run_scope=caps.backend_type,
            )
            registered = self._ledger.register_intent(record)
            if registered.state not in (ExecutionState.PREFLIGHT_CHECKING, ExecutionState.PENDING_CREATE):
                raise SandboxError(
                    f"Execution ({request.run_id}, {request.execution_id}) is already in state {registered.state.value}"
                )
            if registered.state == ExecutionState.PREFLIGHT_CHECKING:
                try:
                    await active_backend.preflight(effective_level)
                except BaseException:
                    self._ledger.transition(request.run_id, request.execution_id, ExecutionState.FAILED_PREFLIGHT)
                    raise
                self._ledger.transition(request.run_id, request.execution_id, ExecutionState.PENDING_CREATE)

            egress_endpoint: str | None = None
            egress_token: str | None = None
            if request.network_mode == "egress-gateway" and self._vault is not None:
                lease = self._vault.issue_lease(
                    run_id=request.run_id,
                    execution_id=request.execution_id,
                    allowed_domains=request.allowed_domains,
                    secret_bindings=request.secret_bindings,
                    max_calls=request.max_calls,
                    role_budgets=request.role_budgets,
                    allow_loopback_upstream=request.allow_loopback_upstream,
                    wire_api=request.wire_api,  # type: ignore[arg-type]
                    upstream_base_url=request.upstream_base_url,
                    upstream_api_key=request.upstream_api_key,
                    upstream_model=request.upstream_model,
                    deadline_at=deadline_at,
                )
                egress_endpoint = (
                    ticket.vault_endpoint
                    if ticket is not None and ticket.vault_endpoint
                    else self._vault.endpoint_for_reachability(caps.effective_vault_reachability)
                )
                egress_token = lease.lease_token

            spec = _build_sandbox_spec(
                request,
                isolation_level=effective_level,
                egress_endpoint=egress_endpoint,
                egress_token=egress_token,
            )

            handle_id = await active_backend.create(spec)
            self._ledger.transition(
                request.run_id,
                request.execution_id,
                ExecutionState.RUNNING,
                handle_id=handle_id,
            )
            if request.files:
                tar_bytes = pack_relative_tar(dict(request.files))
                await active_backend.copy_in(handle_id, tar_bytes, request.working_dir)
            timeout_sec = max(0.05, deadline_at - time.time())
            exec_res = await active_backend.exec(
                handle_id,
                request.argv,
                command_id=uuid.uuid4().hex,
                timeout_sec=timeout_sec,
                no_change_timeout_sec=request.no_change_timeout_sec,
            )
            self._ledger.transition(
                request.run_id,
                request.execution_id,
                ExecutionState.COLLECTING_ARTIFACTS,
            )
            if request.result_paths:
                raw_out, manifest = await active_backend.copy_out(handle_id, request.result_paths)
                clean_tar, manifest = sanitize_copy_out_tar(raw_out)
                result_files = extract_tar_to_bytes_map(clean_tar)
            body_completed = True
        finally:
            cleanup_errors: list[Exception] = []
            if lease is not None and self._vault is not None:
                try:
                    receipt = self._vault.revoke_lease(lease.lease_token)
                    self._ledger.save_metering(request.run_id, request.execution_id, receipt)
                    audit_saved = True
                except Exception as exc:  # noqa: BLE001
                    cleanup_errors.append(exc)
            if self._mailbox is not None:
                try:
                    self._mailbox.release(request.run_id, request.execution_id)
                except Exception as exc:  # noqa: BLE001
                    cleanup_errors.append(exc)
            if handle_id is not None:
                try:
                    cur_record = self._ledger.get(request.run_id, request.execution_id)
                    if cur_record is not None and cur_record.state in (
                        ExecutionState.PENDING_CREATE,
                        ExecutionState.RUNNING,
                        ExecutionState.COLLECTING_ARTIFACTS,
                    ):
                        self._ledger.transition(request.run_id, request.execution_id, ExecutionState.DESTROYING)
                    cleanup_confirmed = await active_backend.destroy(handle_id)
                    if cleanup_confirmed:
                        self._ledger.transition(request.run_id, request.execution_id, ExecutionState.CLEANUP_CONFIRMED)
                except Exception as exc:  # noqa: BLE001
                    cleanup_errors.append(exc)
            if ticket is not None and self._admission is not None:
                try:
                    await self._admission.release(ticket)
                except Exception as exc:  # noqa: BLE001
                    cleanup_errors.append(exc)
            if cleanup_errors:
                if body_completed:
                    for extra_exc in cleanup_errors[1:]:
                        _LOG.warning("Additional SandboxRunner cleanup error: %s", extra_exc)
                    raise cleanup_errors[0]
                for err in cleanup_errors:
                    _LOG.warning("SandboxRunner cleanup error during active failure: %s", err)

        if exec_res is None:
            raise RuntimeError("SandboxRunner produced no ExecResult")
        return SandboxRunOutcome(
            run_id=request.run_id,
            execution_id=request.execution_id,
            backend_type=caps.backend_type,
            isolation_level=effective_level,
            exec_result=exec_res,
            result_files=result_files,
            manifest=manifest,
            cleanup_confirmed=cleanup_confirmed,
            metering_receipt=receipt,
            audit_saved=audit_saved,
            node_id=ticket.node_id if ticket is not None else None,
            ticket_id=ticket.ticket_id if ticket is not None else None,
        )

    async def run_agent(
        self,
        runtime_spec: AgentRuntimeSpec,
        *,
        run_id: str,
        execution_id: str,
        isolation_level: IsolationLevel = "runc",
        network_mode: NetworkMode = "egress-gateway",
        deadline_at: float = 0.0,
        files: Mapping[str, bytes] | None = None,
        argv_override: Sequence[str] | None = None,
        mounts: Sequence[MountSpec] = (),
        upstream_base_url: str | None = None,
        upstream_api_key: str | None = None,
        max_calls: int = 11,
        allow_loopback_upstream: bool = False,
    ) -> SandboxRunOutcome:
        """Execute any declaratively defined AgentRuntimeSpec without touching broker internals."""
        if runtime_spec.needs_mailbox and self._mailbox is None:
            raise ValueError(f"AgentRuntimeSpec {runtime_spec.name!r} requires a configured HostMailbox")
        argv = tuple(argv_override) if argv_override is not None else runtime_spec.command
        req = SandboxRunRequest(
            run_id=run_id,
            execution_id=execution_id,
            argv=argv,
            role="candidate",
            isolation_level=isolation_level,
            network_mode=network_mode,
            deadline_at=deadline_at,
            image=runtime_spec.image,
            mounts=mounts,
            files=dict(files or {}),
            result_paths=runtime_spec.result_paths,
            max_calls=max_calls,
            allow_loopback_upstream=allow_loopback_upstream,
            wire_api=runtime_spec.wire_api,
            upstream_base_url=upstream_base_url,
            upstream_api_key=upstream_api_key,
        )
        return await self.execute(req)

    async def reconcile(self, *, now: float | None = None) -> list[str]:
        """Destroy any expired or dangling handles belonging to this backend and confirm cleanup."""
        confirmed_ids: list[str] = []
        local_type = self._backend.capabilities().backend_type
        for rec in self._ledger.list_expired(now=now):
            if not rec.handle_id:
                continue
            if rec.backend_type and rec.backend_type != local_type:
                continue
            if rec.state in (
                ExecutionState.PENDING_CREATE,
                ExecutionState.RUNNING,
                ExecutionState.COLLECTING_ARTIFACTS,
            ):
                self._ledger.transition(rec.run_id, rec.execution_id, ExecutionState.DESTROYING)
            if await self._backend.destroy(rec.handle_id):
                self._ledger.transition(rec.run_id, rec.execution_id, ExecutionState.CLEANUP_CONFIRMED)
                confirmed_ids.append(rec.execution_id)
        return confirmed_ids
