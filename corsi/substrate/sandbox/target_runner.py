# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Reusable backend-agnostic Stage A sandbox runner for sandbox_image targets."""

from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from corsi.contracts.evaluation_artifacts import ArtifactEntry, ArtifactManifest
from corsi.substrate.sandbox.backends.protocol import (
    BackendCapabilities,
    ExecResult,
    ExecutionRecord,
    ExecutionRole,
    ExecutionState,
    IsolationLevel,
    MountSpec,
    NetworkMode,
    SandboxBackend,
    SandboxSpec,
    SandboxUnavailableError,
    SnapshotCapable,
)
from corsi.substrate.sandbox.control.admission import (
    AdmissionController,
    PlacementTicket,
    resolve_ticket_backend,
)
from corsi.substrate.sandbox.control.ledger import LedgerStore
from corsi.substrate.sandbox.docker_api import DockerError
from corsi.substrate.sandbox.egress.guard import SecretBinding
from corsi.substrate.sandbox.egress.metering import EgressLease, LeaseProvider, MeteringReceipt
from corsi.substrate.sandbox.errors import SandboxError, SandboxHandoffError
from corsi.substrate.sandbox.payload import (
    extract_tar_to_bytes_map,
    pack_relative_tar,
    relative_path,
    sanitize_copy_out_tar,
)

_LOG = logging.getLogger(__name__)
HandoffMode = Literal["auto", "snapshot", "bundle"]
ResolvedHandoffMode = Literal["snapshot", "bundle"]


@dataclass(frozen=True)
class SandboxStageAOptions:
    """Inputs for executing a Stage A candidate inside an isolated sandbox."""

    run_id: str
    execution_id: str
    snapshot_id: str
    task_id: str
    agent_argv: Sequence[str]
    image: str
    working_dir: str = "/workspace"
    role: ExecutionRole = "candidate"
    isolation_level: IsolationLevel = "runc"
    cpu_quota_cores: int = 1
    memory_limit_bytes: int = 512 * 1024 * 1024
    timeout_sec: float = 120.0
    deadline_at: float = 0.0
    handoff_mode: HandoffMode = "auto"
    candidate_network_mode: NetworkMode = "no-network"
    collect_paths: Sequence[str] = (".",)
    mounts: Sequence[MountSpec] = ()
    public_files: Mapping[str, bytes] = field(default_factory=dict)
    agent_files: Mapping[str, bytes] = field(default_factory=dict)
    instruction: str = ""
    allowed_domains: Sequence[str] = ()
    secret_bindings: Sequence[SecretBinding] = ()
    max_calls: int = 11
    allow_loopback_upstream: bool = False
    wire_api: Literal["chat", "responses", "messages"] = "chat"
    upstream_base_url: str | None = None
    upstream_api_key: str | None = None
    upstream_model: str | None = None
    egress_endpoint: str | None = None
    egress_token: str | None = None
    provider: str = "openai-compatible"
    queue_timeout_sec: float | None = None


@dataclass(frozen=True)
class SandboxStageAResult:
    """Outputs, manifest, bundle, and metering produced by Stage A."""

    manifest: ArtifactManifest
    bundle_tar: bytes | None
    exec_result: ExecResult
    metering_receipt: MeteringReceipt | None
    handoff_mode: ResolvedHandoffMode
    token_usage: dict[str, Any] | None
    cleanup_confirmed: bool
    oom_killed: bool
    timed_out: bool
    backend_type: str = ""
    node_id: str | None = None
    ticket_id: str | None = None


def select_handoff_mode(backend: SandboxBackend, requested: HandoffMode = "auto") -> ResolvedHandoffMode:
    """Select snapshot or bundle handoff without silent downgrade."""
    caps = backend.capabilities()
    can_snapshot = isinstance(backend, SnapshotCapable) and caps.supports_snapshot_resume
    if requested == "snapshot":
        if not can_snapshot:
            raise SandboxUnavailableError(
                f"Backend {caps.backend_type!r} does not support snapshot handoff"
            )
        return "snapshot"
    if requested == "bundle":
        return "bundle"
    if requested != "auto":
        raise ValueError(f"Unsupported handoff_mode: {requested!r}")
    return "snapshot" if can_snapshot else "bundle"


def metering_receipt_to_token_usage(
    receipt: MeteringReceipt,
    *,
    provider: str,
    model: str,
) -> dict[str, Any]:
    """Convert an EgressVaultServer MeteringReceipt into CO-RSI's TargetResult token_usage."""
    usage_map = receipt.usage_tokens or {}
    input_tokens = int(usage_map.get("input_tokens", 0))
    output_tokens = int(usage_map.get("output_tokens", 0))
    complete = bool(receipt.audit_complete and not receipt.unknown_usage)
    return {
        "provider": provider or "openai-compatible",
        "model": model or "",
        "complete": complete,
        "granularity": "aggregate",
        "call_count": int(receipt.physical_calls),
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
        },
    }


def _merge_stage_a_files(options: SandboxStageAOptions) -> dict[str, bytes]:
    merged = {relative_path(k): v for k, v in options.public_files.items()}
    if options.instruction and "instruction.md" not in merged:
        merged["instruction.md"] = options.instruction.encode("utf-8")
    for rel, data in options.agent_files.items():
        merged[relative_path(rel)] = data
    return merged


def _empty_stage_a_manifest(options: SandboxStageAOptions, handoff_mode: ResolvedHandoffMode) -> ArtifactManifest:
    return ArtifactManifest(
        schema_version="1.0",
        run_id=options.run_id,
        execution_id=options.execution_id,
        snapshot_id=options.snapshot_id,
        collected=(),
        task_id=options.task_id,
        handoff_mode=handoff_mode,
        working_dir=options.working_dir,
    )


def _issue_stage_a_lease(
    vault: LeaseProvider | None,
    options: SandboxStageAOptions,
    caps: BackendCapabilities,
    *,
    vault_endpoint_override: str | None = None,
) -> tuple[EgressLease | None, str | None, str | None]:
    if options.candidate_network_mode != "egress-gateway":
        return None, None, None
    if vault is None:
        if vault_endpoint_override or options.egress_endpoint:
            return None, vault_endpoint_override or options.egress_endpoint, options.egress_token
        raise SandboxUnavailableError("egress-gateway mode requires an active EgressVaultServer")
    deadline_at = options.deadline_at if options.deadline_at > 0 else time.time() + options.timeout_sec + 30.0
    lease = vault.issue_lease(
        run_id=options.run_id,
        execution_id=options.execution_id,
        allowed_domains=options.allowed_domains,
        secret_bindings=options.secret_bindings,
        max_calls=options.max_calls,
        allow_loopback_upstream=options.allow_loopback_upstream,
        wire_api=options.wire_api,
        upstream_base_url=options.upstream_base_url,
        upstream_api_key=options.upstream_api_key,
        upstream_model=options.upstream_model,
        deadline_at=deadline_at,
    )
    endpoint = vault_endpoint_override or vault.endpoint_for_reachability(caps.effective_vault_reachability)
    return lease, endpoint, lease.lease_token


def _revoke_lease(
    vault: LeaseProvider | None,
    ledger: LedgerStore | None,
    lease: EgressLease | None,
    options: SandboxStageAOptions,
    existing: MeteringReceipt | None,
) -> MeteringReceipt | None:
    if existing is not None or lease is None or vault is None:
        return existing
    receipt = vault.revoke_lease(lease.lease_token)
    if ledger is not None:
        ledger.save_metering(options.run_id, options.execution_id, receipt)
    return receipt


def _register_ledger(
    ledger: LedgerStore | None,
    options: SandboxStageAOptions,
    caps: BackendCapabilities,
    *,
    isolation_level: IsolationLevel,
    ticket: PlacementTicket | None = None,
) -> None:
    if ledger is None:
        return
    digest = hashlib.sha256(f"{options.task_id}:{options.run_id}:{options.execution_id}".encode()).hexdigest()
    deadline_at = options.deadline_at if options.deadline_at > 0 else time.time() + options.timeout_sec + 30.0
    rec = ExecutionRecord(
        run_id=options.run_id,
        execution_id=options.execution_id,
        role=options.role,
        request_digest=digest,
        deadline_at=deadline_at,
        state=ExecutionState.PREFLIGHT_CHECKING,
        backend_type=caps.backend_type,
        isolation_level=isolation_level,
        remote_instance_id=ticket.node_id if ticket is not None else None,
        idempotency_key=ticket.ticket_id if ticket is not None else None,
        run_scope=caps.backend_type,
    )
    registered = ledger.register_intent(rec)
    if registered.state not in (ExecutionState.PREFLIGHT_CHECKING, ExecutionState.PENDING_CREATE):
        raise SandboxError(
            f"Execution ({options.run_id}, {options.execution_id}) is already in state {registered.state.value}"
        )


def _transition_ledger(
    ledger: LedgerStore | None,
    options: SandboxStageAOptions,
    new_state: ExecutionState,
    **updates: Any,
) -> None:
    if ledger is not None:
        ledger.transition(options.run_id, options.execution_id, new_state, **updates)


async def _capture_bundle_manifest(
    backend: SandboxBackend,
    handle_id: str,
    options: SandboxStageAOptions,
) -> tuple[ArtifactManifest, bytes | None]:
    if not options.collect_paths:
        return _empty_stage_a_manifest(options, "bundle"), None
    raw_tar, _ = await backend.copy_out(handle_id, options.collect_paths)
    clean_tar, clean_meta = sanitize_copy_out_tar(raw_tar, collect_rejected=True)
    extracted = extract_tar_to_bytes_map(clean_tar)
    entries = tuple(
        ArtifactEntry(
            path=rel_path,
            sha256=hashlib.sha256(data).hexdigest(),
            size_bytes=len(data),
        )
        for rel_path, data in sorted(extracted.items())
    )
    manifest = ArtifactManifest(
        schema_version="1.0",
        run_id=options.run_id,
        execution_id=options.execution_id,
        snapshot_id=options.snapshot_id,
        collected=entries,
        rejected_unsafe=tuple(clean_meta.get("rejected", ())),
        task_id=options.task_id,
        handoff_mode="bundle",
        working_dir=options.working_dir,
    )
    return manifest, clean_tar


def _is_retryable_handoff_error(exc: Exception) -> bool:
    if isinstance(exc, (SandboxUnavailableError, TimeoutError, OSError)):
        return True
    return isinstance(exc, DockerError) and exc.status >= 500


async def _perform_stage_a_handoff(
    active_backend: SandboxBackend,
    handle_id: str,
    options: SandboxStageAOptions,
    handoff_mode: ResolvedHandoffMode,
) -> tuple[ArtifactManifest, bytes | None]:
    if handoff_mode == "snapshot":
        if not isinstance(active_backend, SnapshotCapable):
            raise SandboxUnavailableError("Backend does not implement SnapshotCapable")
        snapshot_ref = await active_backend.snapshot(handle_id)
        manifest = ArtifactManifest(
            schema_version="1.0",
            run_id=options.run_id,
            execution_id=options.execution_id,
            snapshot_id=options.snapshot_id,
            task_id=options.task_id,
            handoff_mode="snapshot",
            snapshot_ref=snapshot_ref,
            working_dir=options.working_dir,
        )
        return manifest, None
    return await _capture_bundle_manifest(active_backend, handle_id, options)


async def _destroy_and_record(
    backend: SandboxBackend,
    ledger: LedgerStore | None,
    options: SandboxStageAOptions,
    handle_id: str | None,
) -> bool:
    if handle_id is None:
        return True
    if ledger is not None:
        cur = ledger.get(options.run_id, options.execution_id)
        if cur is not None and cur.state in (
            ExecutionState.PENDING_CREATE,
            ExecutionState.RUNNING,
            ExecutionState.COLLECTING_ARTIFACTS,
        ):
            _transition_ledger(ledger, options, ExecutionState.DESTROYING)
    destroyed = await backend.destroy(handle_id)
    if destroyed and ledger is not None:
        _transition_ledger(ledger, options, ExecutionState.CLEANUP_CONFIRMED)
    return destroyed


def _build_stage_a_spec(
    options: SandboxStageAOptions,
    *,
    isolation_level: IsolationLevel,
    endpoint: str | None = None,
    token: str | None = None,
) -> SandboxSpec:
    env_whitelist = {"OPENAI_MODEL": options.upstream_model} if options.upstream_model else {}
    return SandboxSpec(
        run_id=options.run_id,
        execution_id=options.execution_id,
        role=options.role,
        isolation_level=isolation_level,
        network_mode=options.candidate_network_mode,
        cpu_quota_cores=options.cpu_quota_cores,
        memory_limit_bytes=options.memory_limit_bytes,
        allowed_domains=tuple(options.allowed_domains),
        env_whitelist=env_whitelist,
        image=options.image,
        mounts=tuple(options.mounts),
        egress_endpoint=endpoint,
        egress_token=token,
        working_dir=options.working_dir,
    )


async def run_sandbox_stage_a(
    backend: SandboxBackend,
    options: SandboxStageAOptions,
    *,
    vault: LeaseProvider | None = None,
    ledger: LedgerStore | None = None,
    admission: AdmissionController | None = None,
    executor: Callable[[SandboxBackend, str, SandboxStageAOptions], Awaitable[ExecResult]] | None = None,
) -> SandboxStageAResult:
    """Execute Stage A in an isolated sandbox and produce a snapshot or bundle manifest."""
    if not options.agent_argv:
        raise ValueError("Stage A requires non-empty agent_argv")

    ticket: PlacementTicket | None = None
    active_backend = backend
    handle_id: str | None = None
    lease: EgressLease | None = None
    receipt: MeteringReceipt | None = None
    bundle_tar: bytes | None = None
    cleanup_confirmed = False
    timed_out = False
    oom_killed = False
    exec_result: ExecResult | None = None
    handoff_mode: ResolvedHandoffMode = "bundle"
    backend_type = ""
    manifest = _empty_stage_a_manifest(options, handoff_mode)
    handoff_error: Exception | None = None
    body_completed = False

    try:
        if admission is not None:
            probe_spec = _build_stage_a_spec(options, isolation_level=options.isolation_level)
            ticket = await admission.acquire(probe_spec, queue_timeout_sec=options.queue_timeout_sec)
            active_backend = resolve_ticket_backend(backend, ticket)

        routed_to_other_backend = ticket is not None and ticket.backend is not None and active_backend is not backend
        effective_handoff_mode = options.handoff_mode
        if routed_to_other_backend:
            if options.handoff_mode == "snapshot":
                raise SandboxUnavailableError(
                    f"PlacementTicket routed execution to backend {ticket.backend!r}; "
                    "explicit snapshot handoff cannot cross backend boundaries"
                )
            if options.handoff_mode == "auto":
                effective_handoff_mode = "bundle"

        effective_level = (
            ticket.isolation_level if ticket is not None and ticket.isolation_level else options.isolation_level
        )
        caps = active_backend.capabilities()
        backend_type = caps.backend_type
        if any(mount.kind == "bind" for mount in options.mounts) and not caps.supports_host_bind_mounts:
            raise SandboxUnavailableError(
                f"Backend {caps.backend_type!r} does not support host bind mounts; deliver files via agent_files"
            )
        handoff_mode = select_handoff_mode(active_backend, effective_handoff_mode)
        manifest = _empty_stage_a_manifest(options, handoff_mode)
        _register_ledger(ledger, options, caps, isolation_level=effective_level, ticket=ticket)

        try:
            await active_backend.preflight(effective_level)
        except BaseException:
            _transition_ledger(ledger, options, ExecutionState.FAILED_PREFLIGHT)
            raise

        lease, endpoint, token = _issue_stage_a_lease(
            vault,
            options,
            caps,
            vault_endpoint_override=ticket.vault_endpoint if ticket is not None else None,
        )
        stage_a_spec = _build_stage_a_spec(
            options,
            isolation_level=effective_level,
            endpoint=endpoint,
            token=token,
        )

        _transition_ledger(ledger, options, ExecutionState.PENDING_CREATE)
        handle_id = await active_backend.create(stage_a_spec)
        _transition_ledger(ledger, options, ExecutionState.RUNNING, handle_id=handle_id)

        stage_a_files = _merge_stage_a_files(options)
        if stage_a_files:
            await active_backend.copy_in(handle_id, pack_relative_tar(stage_a_files), options.working_dir)

        if executor is not None:
            exec_result = await executor(active_backend, handle_id, options)
        else:
            exec_result = await active_backend.exec(
                handle_id,
                options.agent_argv,
                command_id=f"{options.execution_id}:stage_a",
                timeout_sec=options.timeout_sec,
            )
        receipt = _revoke_lease(vault, ledger, lease, options, receipt)

        timed_out = exec_result.timed_out or exec_result.exit_code == 124
        oom_killed = (
            exec_result.exit_code == 137
            and exec_result.peak_memory_bytes is not None
            and stage_a_spec.memory_limit_bytes is not None
            and exec_result.peak_memory_bytes >= stage_a_spec.memory_limit_bytes
        )
        if not timed_out and not oom_killed:
            _transition_ledger(ledger, options, ExecutionState.COLLECTING_ARTIFACTS)
            try:
                manifest, bundle_tar = await _perform_stage_a_handoff(
                    active_backend,
                    handle_id,
                    options,
                    handoff_mode,
                )
            except Exception as exc:  # noqa: BLE001
                handoff_error = exc
        body_completed = handoff_error is None
    finally:
        cleanup_errors: list[Exception] = []
        try:
            receipt = _revoke_lease(vault, ledger, lease, options, receipt)
        except Exception as exc:  # noqa: BLE001
            cleanup_errors.append(exc)
        try:
            cleanup_confirmed = await _destroy_and_record(active_backend, ledger, options, handle_id)
        except Exception as exc:  # noqa: BLE001
            cleanup_errors.append(exc)
        if ticket is not None and admission is not None:
            try:
                await admission.release(ticket)
            except Exception as exc:  # noqa: BLE001
                cleanup_errors.append(exc)
        if cleanup_errors:
            if body_completed:
                for extra_exc in cleanup_errors[1:]:
                    _LOG.warning("Additional Stage A cleanup error: %s", extra_exc)
                raise cleanup_errors[0]
            for err in cleanup_errors:
                _LOG.warning("Stage A cleanup error during active failure: %s", err)

    if exec_result is None:
        raise SandboxError("Stage A execution did not produce an ExecResult")
    token_usage = (
        metering_receipt_to_token_usage(
            receipt,
            provider=options.provider,
            model=options.upstream_model or "",
        )
        if receipt is not None
        else None
    )
    if handoff_error is not None:
        raise SandboxHandoffError(
            f"Stage A {handoff_mode} handoff failed: {handoff_error}",
            handoff_mode=handoff_mode,
            token_usage=token_usage,
            metering_receipt=receipt,
            exec_result=exec_result,
            cleanup_confirmed=cleanup_confirmed,
            retryable=_is_retryable_handoff_error(handoff_error),
            backend_type=backend_type,
            node_id=ticket.node_id if ticket is not None else None,
            ticket_id=ticket.ticket_id if ticket is not None else None,
        ) from handoff_error
    return SandboxStageAResult(
        manifest=manifest,
        bundle_tar=bundle_tar,
        exec_result=exec_result,
        metering_receipt=receipt,
        handoff_mode=handoff_mode,
        token_usage=token_usage,
        cleanup_confirmed=cleanup_confirmed,
        oom_killed=oom_killed,
        timed_out=timed_out,
        backend_type=backend_type,
        node_id=ticket.node_id if ticket is not None else None,
        ticket_id=ticket.ticket_id if ticket is not None else None,
    )
