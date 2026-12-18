# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Reusable compliance contract suite for third-party and production SandboxBackend plugins."""

from __future__ import annotations

import asyncio
import uuid

import pytest

from corsi.substrate.sandbox.backends.protocol import (
    BackendCapacity,
    CapacityProbeCapable,
    IsolationLevel,
    SandboxBackend,
    SandboxSpec,
    SandboxUnavailableError,
    SnapshotCapable,
)
from corsi.substrate.sandbox.control.admission import AdmissionController, PlacementTicket
from corsi.substrate.sandbox.payload import extract_tar_to_bytes_map, pack_relative_tar, sanitize_copy_out_tar


async def verify_sandbox_backend_contract(
    backend: SandboxBackend,
    *,
    image: str | None = None,
    required_level: IsolationLevel | None = None,
) -> None:
    """Exercise required 7-method SandboxBackend invariants plus optional capability protocols."""
    caps = backend.capabilities()
    if isinstance(backend, CapacityProbeCapable):
        capacity = await backend.probe_capacity()
        assert isinstance(capacity, BackendCapacity)
        assert capacity.backend_type == caps.backend_type
        assert capacity.active_executions >= 0
    level = required_level or caps.isolation_level
    await backend.preflight(level)

    run_id = f"contract-{uuid.uuid4().hex[:8]}"
    spec = SandboxSpec(
        run_id=run_id,
        execution_id="exec-1",
        role="candidate",
        isolation_level=level,
        network_mode="no-network",
        cpu_quota_cores=1,
        memory_limit_bytes=256 * 1024 * 1024,
        pids_limit=128,
        image=image,
        working_dir="/tmp/workspace",
        result_paths=("out/hello.txt",),
    )

    handle_id = await backend.create(spec)
    snap_id: str | None = None
    snap_handle_id: str | None = None
    try:
        payload = pack_relative_tar({"in/probe.txt": b"contract-ok\n"})
        await backend.copy_in(handle_id, payload, spec.working_dir)
        exec_res = await backend.exec(
            handle_id,
            ("sh", "-c", "mkdir -p out && cp in/probe.txt out/hello.txt && echo contract"),
            command_id="contract-cmd-1",
            timeout_sec=30.0,
        )
        assert exec_res.exit_code == 0
        assert not exec_res.timed_out

        raw_out, _ = await backend.copy_out(handle_id, ("out/hello.txt",))
        clean_tar, _ = sanitize_copy_out_tar(raw_out)
        extracted = extract_tar_to_bytes_map(clean_tar)
        assert extracted.get("out/hello.txt") == b"contract-ok\n"

        if isinstance(backend, SnapshotCapable) and caps.supports_snapshot_resume:
            snap_id = await backend.snapshot(handle_id)
            bad_snap_spec = SandboxSpec(
                run_id=run_id,
                execution_id="exec-snap-bad-net",
                role="verifier",
                isolation_level=level,
                network_mode="egress-gateway",
                cpu_quota_cores=1,
                memory_limit_bytes=256 * 1024 * 1024,
                pids_limit=128,
                image=image,
                working_dir="/tmp/workspace",
            )
            with pytest.raises((ValueError, SandboxUnavailableError)):
                await backend.create_offline_from_snapshot(snap_id, bad_snap_spec)
            snap_spec = SandboxSpec(
                run_id=run_id,
                execution_id="exec-snap",
                role="verifier",
                isolation_level=level,
                network_mode="no-network",
                cpu_quota_cores=1,
                memory_limit_bytes=256 * 1024 * 1024,
                pids_limit=128,
                image=image,
                working_dir="/tmp/workspace",
            )
            snap_handle_id = await backend.create_offline_from_snapshot(snap_id, snap_spec)
            snap_res = await backend.exec(
                snap_handle_id,
                ("sh", "-c", "cat out/hello.txt"),
                command_id="contract-snap-cmd",
                timeout_sec=30.0,
            )
            assert snap_res.exit_code == 0
    finally:
        if snap_handle_id is not None:
            assert await backend.destroy(snap_handle_id) is True
            assert await backend.destroy(snap_handle_id) is False
        if snap_id is not None and isinstance(backend, SnapshotCapable):
            assert await backend.delete_snapshot(snap_id) is True
            assert await backend.delete_snapshot(snap_id) is False
        assert await backend.destroy(handle_id) is True
        assert await backend.destroy(handle_id) is False


def run_backend_contract_suite(
    backend: SandboxBackend,
    *,
    image: str | None = None,
    required_level: IsolationLevel | None = None,
) -> None:
    """Synchronously execute verify_sandbox_backend_contract for pytest integration."""
    asyncio.run(verify_sandbox_backend_contract(backend, image=image, required_level=required_level))


async def verify_admission_controller_contract(
    controller: AdmissionController,
    *,
    spec: SandboxSpec | None = None,
) -> PlacementTicket:
    """Exercise AdmissionController acquire/release idempotency and ticket validation."""
    probe_spec = spec or SandboxSpec(
        run_id=f"adm-{uuid.uuid4().hex[:8]}",
        execution_id="exec-adm-1",
        role="candidate",
        isolation_level="runc",
        network_mode="no-network",
        cpu_quota_cores=1,
        memory_limit_bytes=256 * 1024 * 1024,
        pids_limit=128,
        working_dir="/tmp/workspace",
    )
    ticket = await controller.acquire(probe_spec, queue_timeout_sec=5.0)
    try:
        assert isinstance(ticket, PlacementTicket)
        assert ticket.ticket_id
    finally:
        await controller.release(ticket)
        await controller.release(ticket)
    return ticket


def run_admission_contract_suite(
    controller: AdmissionController,
    *,
    spec: SandboxSpec | None = None,
) -> PlacementTicket:
    """Synchronously execute verify_admission_controller_contract for pytest integration."""
    return asyncio.run(verify_admission_controller_contract(controller, spec=spec))
