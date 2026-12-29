# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for sandbox SPI contracts: capacity probe, admission routing, and control-plane SPIs."""

from __future__ import annotations

import asyncio
import importlib.metadata
import io
import sys
import tarfile
import time
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from corsi.application.sandbox_environment import managed_sandbox_session, resolve_sandbox_environment
from corsi.substrate.sandbox.backends import registry as backend_registry_mod
from corsi.substrate.sandbox.backends.protocol import (
    BackendCapabilities,
    BackendCapacity,
    CapacityProbeCapable,
    ExecResult,
    ExecutionRecord,
    ExecutionState,
    IsolationLevel,
    MountSpec,
    SandboxSpec,
    SandboxUnavailableError,
    SnapshotCapable,
)
from corsi.substrate.sandbox.backends.registry import BACKEND_ENTRY_POINT_GROUP, BackendRegistry
from corsi.substrate.sandbox.control import admission as admission_mod
from corsi.substrate.sandbox.control.admission import (
    ADMISSION_ENTRY_POINT_GROUP,
    AdmissionController,
    AdmissionRegistry,
    LocalDirectAdmission,
    PlacementTicket,
    create_admission,
)
from corsi.substrate.sandbox.control.ledger import LedgerStore
from corsi.substrate.sandbox.control.runner import SandboxRunner, SandboxRunRequest
from corsi.substrate.sandbox.egress.metering import EgressLease, LeaseProvider, MeteringReceipt
from corsi.substrate.sandbox.egress.vault import EgressVaultServer
from corsi.substrate.sandbox.errors import SandboxError, SandboxHandoffError
from corsi.substrate.sandbox.payload import pack_relative_tar
from corsi.substrate.sandbox.target_runner import SandboxStageAOptions, run_sandbox_stage_a
from tests.support.sandbox_backend_contract import run_admission_contract_suite

pytestmark = pytest.mark.unit


class _InMemoryRoutedBackend:
    """Minimal SandboxBackend + CapacityProbeCapable test plugin supporting custom options."""

    def __init__(
        self,
        *,
        backend_type: str = "routed_k8s",
        node_id: str = "pool-a",
        isolation_level: IsolationLevel = "runc",
        region: str = "cn-north-4",
        destroy_error: Exception | None = None,
        supports_snapshot: bool = False,
        vault_reachability: Any = "external",
    ) -> None:
        self._backend_type = backend_type
        self._node_id = node_id
        self._isolation_level: IsolationLevel = isolation_level
        self.region = region
        self._destroy_error = destroy_error
        self._supports_snapshot = supports_snapshot
        self._vault_reachability = vault_reachability
        self.events: list[str] = []
        self.specs: list[SandboxSpec] = []
        self.destroyed_ids: list[str] = []
        self._trees: dict[str, dict[str, bytes]] = {}
        self._seq = 0

    async def preflight(self, required_level: IsolationLevel) -> None:
        del required_level
        self.events.append("preflight")

    def capabilities(self) -> BackendCapabilities:
        return BackendCapabilities(
            backend_type=self._backend_type,
            isolation_level=self._isolation_level,
            supports_offline_nic_removal=False,
            supports_cgroup_v2_memory_current=False,
            supports_snapshot_resume=self._supports_snapshot,
            supports_enforced_egress_gateway=True,
            supports_host_bind_mounts=False,
            vault_reachability=self._vault_reachability,
        )

    async def probe_capacity(self) -> BackendCapacity:
        return BackendCapacity(
            backend_type=self._backend_type,
            available_cpu_cores=16.0,
            available_memory_bytes=32 * 1024 * 1024 * 1024,
            available_gpu_count=0,
            available_slots=8,
            active_executions=len(self._trees),
            queue_depth=0,
            node_id=self._node_id,
            cached_images=("python:3.11.5-slim",),
        )

    async def create(self, spec: SandboxSpec) -> str:
        self._seq += 1
        hid = f"{self._backend_type}-{self._seq}"
        self.events.append("create")
        self.specs.append(spec)
        self._trees[hid] = {}
        return hid

    async def copy_in(self, handle_id: str, tar_stream: bytes, dest_dir: str) -> None:
        del dest_dir
        self.events.append("copy_in")
        with tarfile.open(fileobj=io.BytesIO(tar_stream), mode="r:*") as tf:
            for member in tf:
                if member.isfile():
                    fh = tf.extractfile(member)
                    assert fh is not None
                    self._trees[handle_id][member.name.lstrip("./")] = fh.read()

    async def exec(
        self,
        handle_id: str,
        argv: Any,
        *,
        command_id: str,
        timeout_sec: float,
        no_change_timeout_sec: float | None = None,
    ) -> ExecResult:
        del argv, timeout_sec, no_change_timeout_sec
        self.events.append("exec")
        self._trees[handle_id]["out/hello.txt"] = self._trees[handle_id].get("in/probe.txt", b"ok\n")
        return ExecResult(
            command_id=command_id,
            exit_code=0,
            stdout="routed ok",
            stderr="",
            duration_ms=4,
            peak_memory_bytes=None,
            timed_out=False,
        )

    async def copy_out(self, handle_id: str, paths: Any) -> tuple[bytes, dict[str, Any]]:
        self.events.append("copy_out")
        selected = {p: self._trees[handle_id][p] for p in paths if p in self._trees.get(handle_id, {})}
        return pack_relative_tar(selected), {"files": list(selected)}

    async def destroy(self, handle_id: str) -> bool:
        self.events.append("destroy")
        self.destroyed_ids.append(handle_id)
        if self._destroy_error is not None:
            raise self._destroy_error
        return self._trees.pop(handle_id, None) is not None


class _SnapshotRoutedBackend(_InMemoryRoutedBackend):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(supports_snapshot=True, **kwargs)
        self._snapshots: dict[str, dict[str, bytes]] = {}

    async def snapshot(self, handle_id: str) -> str:
        sid = f"snap-{handle_id}"
        self._snapshots[sid] = dict(self._trees[handle_id])
        return sid

    async def create_offline_from_snapshot(self, snapshot_id: str, spec: SandboxSpec) -> str:
        if spec.network_mode != "no-network":
            raise SandboxUnavailableError("Snapshot restore requires 'no-network'")
        hid = await self.create(spec)
        self._trees[hid] = dict(self._snapshots[snapshot_id])
        return hid

    async def delete_snapshot(self, snapshot_id: str) -> bool:
        return self._snapshots.pop(snapshot_id, None) is not None


class _DynamicRoutedAdmission:
    def __init__(self, *, backend_path: str, backend_options: dict[str, Any] | None = None) -> None:
        self.backend_path = backend_path
        self.backend_options = dict(backend_options or {})
        self.acquired: list[SandboxSpec] = []
        self.released: list[PlacementTicket] = []

    async def acquire(self, spec: SandboxSpec, *, queue_timeout_sec: float | None = None) -> PlacementTicket:
        del queue_timeout_sec
        self.acquired.append(spec)
        return PlacementTicket(
            ticket_id=f"ticket-{len(self.acquired)}",
            backend=self.backend_path,
            backend_options=self.backend_options,
            isolation_level="runc",
            vault_endpoint="https://vault.cluster.internal:8443",
            node_id="k8s-node-07",
            lease_expires_at=4_000_000_000.0,
        )

    async def release(self, ticket: PlacementTicket) -> None:
        self.released.append(ticket)


class _ExternalLeaseProvider:
    def __init__(self) -> None:
        self.issued: list[str] = []
        self.revoked: list[str] = []
        self.stopped = False

    def issue_lease(self, *, run_id: str, execution_id: str, **kwargs: Any) -> EgressLease:
        token = f"ext-lease-{run_id}-{execution_id}"
        self.issued.append(token)
        return EgressLease(
            lease_token=token,
            run_id=run_id,
            execution_id=execution_id,
            allowed_domains=tuple(kwargs.get("allowed_domains", ())),
            max_calls=int(kwargs.get("max_calls", 11)),
        )

    def revoke_lease(self, lease_token: str) -> MeteringReceipt:
        self.revoked.append(lease_token)
        return MeteringReceipt(
            run_id="run-ext",
            execution_id="exec-ext",
            physical_calls=1,
            usage_tokens={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
            budget_rejections={},
            security_violations=(),
            audit_complete=True,
        )

    def endpoint_for_reachability(self, reachability: str) -> str:
        del reachability
        return "https://vault.central.internal:9443"

    def stop(self) -> None:
        self.stopped = True


class _InMemoryLedgerStore:
    def __init__(self) -> None:
        self.records: dict[tuple[str, str], ExecutionRecord] = {}
        self.metering: dict[tuple[str, str], dict[str, Any]] = {}
        self.closed = False

    def get(self, run_id: str, execution_id: str) -> ExecutionRecord | None:
        return self.records.get((run_id, execution_id))

    def register_intent(self, record: ExecutionRecord) -> ExecutionRecord:
        key = (record.run_id, record.execution_id)
        existing = self.records.get(key)
        if existing is not None:
            return existing
        self.records[key] = record
        return record

    def transition(
        self,
        run_id: str,
        execution_id: str,
        new_state: ExecutionState,
        *,
        handle_id: str | None = None,
        remote_instance_id: str | None = None,
        idempotency_key: str | None = None,
        run_scope: str | None = None,
    ) -> ExecutionRecord:
        rec = self.records[(run_id, execution_id)]
        rec.transition_to(new_state)
        if handle_id is not None:
            rec.handle_id = handle_id
        if remote_instance_id is not None:
            rec.remote_instance_id = remote_instance_id
        if idempotency_key is not None:
            rec.idempotency_key = idempotency_key
        if run_scope is not None:
            rec.run_scope = run_scope
        return rec

    def save_metering(self, run_id: str, execution_id: str, receipt: MeteringReceipt | dict[str, Any]) -> None:
        payload = receipt.to_dict() if hasattr(receipt, "to_dict") else dict(receipt)
        self.metering[(run_id, execution_id)] = payload

    def list_expired(self, now: float | None = None) -> list[ExecutionRecord]:
        cutoff = time.time() if now is None else float(now)
        return [
            rec
            for rec in self.records.values()
            if rec.state
            not in (
                ExecutionState.CLEANUP_CONFIRMED,
                ExecutionState.FAILED_PREFLIGHT,
                ExecutionState.CANCELLED_TOMBSTONE,
            )
            and rec.deadline_at > 0
            and rec.deadline_at <= cutoff
        ]

    def close(self) -> None:
        self.closed = True


def test_backend_capacity_validation() -> None:
    assert isinstance(_InMemoryRoutedBackend(), CapacityProbeCapable)
    with pytest.raises(ValueError, match="backend_type"):
        BackendCapacity(backend_type="  ")
    with pytest.raises(ValueError, match="available_cpu_cores"):
        BackendCapacity(backend_type="docker_runc", available_cpu_cores=-1.0)
    with pytest.raises(ValueError, match="available_memory_bytes"):
        BackendCapacity(backend_type="docker_runc", available_memory_bytes=-1)
    with pytest.raises(ValueError, match="sampled_at"):
        BackendCapacity(backend_type="docker_runc", sampled_at=0.0)


def test_non_docker_backend_entry_points_and_fail_closed_guards(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mod_name = "_corsi_fake_cloud_plugin"
    fake_mod = types.ModuleType(mod_name)
    fake_mod.CloudMicroVMBackend = _InMemoryRoutedBackend
    monkeypatch.setitem(sys.modules, mod_name, fake_mod)

    ep = importlib.metadata.EntryPoint(
        name="cloud_microvm",
        value=f"{mod_name}:CloudMicroVMBackend",
        group=BACKEND_ENTRY_POINT_GROUP,
    )
    monkeypatch.setattr(importlib.metadata, "entry_points", lambda: importlib.metadata.EntryPoints((ep,)))

    loaded = BackendRegistry().create("cloud_microvm", region="ap-south-1", isolation_level="microvm")
    assert isinstance(loaded, _InMemoryRoutedBackend)
    assert loaded.region == "ap-south-1"

    cfg = resolve_sandbox_environment(
        {
            "backend": f"{mod_name}:CloudMicroVMBackend",
            "isolation_level": "microvm",
            "network": "egress-gateway",
            "options": {"region": "cn-east-3", "isolation_level": "microvm"},
            "vault_bind_host": "127.0.0.1",
            "vault_advertised_endpoint": "http://10.8.0.2:18080/",
        }
    )
    assert cfg.vault_advertised_endpoint == "http://10.8.0.2:18080"

    with managed_sandbox_session(cfg, ledger_path=tmp_path / "vm.sqlite3") as session:
        assert isinstance(session.backend, _InMemoryRoutedBackend)
        assert session.backend.region == "cn-east-3"
        outcome = asyncio.run(
            session.runner.execute(
                SandboxRunRequest(
                    run_id="r-vm",
                    execution_id="e-vm-1",
                    argv=("echo", "ok"),
                    isolation_level="microvm",
                    network_mode="egress-gateway",
                )
            )
        )
        assert outcome.cleanup_confirmed is True
        assert session.backend.specs[-1].egress_endpoint == "http://10.8.0.2:18080"

    ledger = _InMemoryLedgerStore()
    backend = _InMemoryRoutedBackend(isolation_level="microvm")
    with EgressVaultServer() as vault:
        runner = SandboxRunner(backend, ledger, vault=vault)
        with pytest.raises(SandboxUnavailableError, match="vault_advertised_endpoint"):
            asyncio.run(
                runner.execute(
                    SandboxRunRequest(
                        run_id="r",
                        execution_id="e-no-adv",
                        argv=("echo",),
                        isolation_level="microvm",
                        network_mode="egress-gateway",
                    )
                )
            )
        with pytest.raises(SandboxUnavailableError, match="does not support host bind mounts"):
            asyncio.run(
                runner.execute(
                    SandboxRunRequest(
                        run_id="r",
                        execution_id="e-bind",
                        argv=("echo",),
                        isolation_level="microvm",
                        network_mode="no-network",
                        mounts=(MountSpec(source=str(tmp_path), target="/project", read_only=True, kind="bind"),),
                    )
                )
            )


def test_admission_registry_entry_points_and_contract_suite(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "local" in admission_mod.registered_admissions()
    local = create_admission("local")
    assert isinstance(local, AdmissionController)
    ticket = run_admission_contract_suite(local)
    assert ticket.ticket_id.startswith("local-")

    with pytest.raises(ValueError, match="vault_endpoint"):
        PlacementTicket(ticket_id="t-1", vault_endpoint="ftp://vault.local")
    with pytest.raises(ValueError, match="embed credentials"):
        PlacementTicket(ticket_id="t-2", vault_endpoint="https://user:pass@vault.local")

    # module:Class loading and fail-closed method checks
    path = f"{LocalDirectAdmission.__module__}:{LocalDirectAdmission.__name__}"
    loaded = AdmissionRegistry().create(path)
    assert isinstance(loaded, LocalDirectAdmission)

    with pytest.raises(SandboxUnavailableError, match="missing: acquire, release"):
        AdmissionRegistry().create(f"{BackendCapacity.__module__}:{BackendCapacity.__name__}", backend_type="x")

    # Entry point discovery
    @dataclass
    class _FakeEP:
        name: str
        group: str

        def load(self) -> Any:
            return LocalDirectAdmission

    class _FakeEPs:
        def select(self, *, group: str) -> list[_FakeEP]:
            return [_FakeEP(name="ep-adm", group=group)] if group == ADMISSION_ENTRY_POINT_GROUP else []

    monkeypatch.setattr(admission_mod.importlib.metadata, "entry_points", lambda: _FakeEPs())
    assert isinstance(create_admission("ep-adm"), LocalDirectAdmission)


def test_dynamic_ticket_backend_routing_in_runner_and_stage_a(monkeypatch: pytest.MonkeyPatch) -> None:
    created_routed: list[_SnapshotRoutedBackend] = []

    def _build_routed(**kwargs: Any) -> _SnapshotRoutedBackend:
        inst = _SnapshotRoutedBackend(**kwargs)
        created_routed.append(inst)
        return inst

    reg = backend_registry_mod.get_backend_registry()
    monkeypatch.setitem(reg._factories, "test_routed_k8s", _build_routed)

    default_backend = _InMemoryRoutedBackend(backend_type="default_local", node_id="local")
    ledger = _InMemoryLedgerStore()
    vault = _ExternalLeaseProvider()
    admission = _DynamicRoutedAdmission(
        backend_path="test_routed_k8s",
        backend_options={"backend_type": "k8s_pod", "node_id": "k8s-node-07"},
    )

    # 1. SandboxRunner dynamic routing + ticket release + vault_endpoint override
    runner = SandboxRunner(default_backend, ledger, vault=vault, admission=admission)
    outcome = asyncio.run(
        runner.execute(
            SandboxRunRequest(
                run_id="run-ext",
                execution_id="exec-ext",
                argv=("sh", "-c", "echo hi"),
                network_mode="egress-gateway",
                files={"in/probe.txt": b"routed-bytes\n"},
                result_paths=("out/hello.txt",),
            )
        )
    )
    assert default_backend.events == []
    assert len(created_routed) == 1
    assert created_routed[0].specs[0].egress_endpoint == "https://vault.cluster.internal:8443"
    assert outcome.backend_type == "k8s_pod"
    assert outcome.node_id == "k8s-node-07"
    assert outcome.ticket_id == "ticket-1"
    assert outcome.result_files["out/hello.txt"] == b"routed-bytes\n"
    assert len(admission.released) == 1
    rec = ledger.get("run-ext", "exec-ext")
    assert rec is not None
    assert rec.state == ExecutionState.CLEANUP_CONFIRMED
    assert rec.remote_instance_id == "k8s-node-07"
    assert rec.idempotency_key == "ticket-1"

    # 2. run_sandbox_stage_a dynamic cross-backend routing forces auto -> bundle (not node-local snapshot)
    stage_a = asyncio.run(
        run_sandbox_stage_a(
            default_backend,
            SandboxStageAOptions(
                run_id="run-ext",
                execution_id="exec-stage-a",
                snapshot_id="snap-1",
                task_id="t-1",
                agent_argv=("sh", "-c", "echo stage-a"),
                image="python:3.11.5-slim",
                candidate_network_mode="egress-gateway",
                handoff_mode="auto",
                collect_paths=("out/hello.txt",),
                agent_files={"in/probe.txt": b"stage-a-data\n"},
            ),
            vault=vault,
            ledger=ledger,
            admission=admission,
        )
    )
    assert default_backend.events == []
    assert len(created_routed) == 2
    assert isinstance(created_routed[1], SnapshotCapable)
    assert created_routed[1].specs[0].egress_endpoint == "https://vault.cluster.internal:8443"
    assert stage_a.backend_type == "k8s_pod"
    assert stage_a.node_id == "k8s-node-07"
    assert stage_a.handoff_mode == "bundle"
    assert len(admission.released) == 2

    # Explicit snapshot handoff across dynamically routed backend fails closed and still releases ticket
    with pytest.raises(SandboxUnavailableError, match="cannot cross backend boundaries"):
        asyncio.run(
            run_sandbox_stage_a(
                default_backend,
                SandboxStageAOptions(
                    run_id="run-ext",
                    execution_id="exec-stage-a-snap-fail",
                    snapshot_id="snap-1",
                    task_id="t-1",
                    agent_argv=("sh", "-c", "echo stage-a"),
                    image="python:3.11.5-slim",
                    handoff_mode="snapshot",
                ),
                ledger=ledger,
                admission=admission,
            )
        )
    assert len(admission.released) == 3

    # 3. backend_options without backend fails closed and still releases ticket
    class _BadOptionsAdmission:
        def __init__(self) -> None:
            self.released_count = 0

        async def acquire(self, spec: SandboxSpec, *, queue_timeout_sec: float | None = None) -> PlacementTicket:
            del spec, queue_timeout_sec
            return PlacementTicket(ticket_id="bad-opt", backend_options={"cpu": 4})

        async def release(self, ticket: PlacementTicket) -> None:
            del ticket
            self.released_count += 1

    bad_adm = _BadOptionsAdmission()
    with pytest.raises(SandboxUnavailableError, match="without specifying backend"):
        asyncio.run(
            run_sandbox_stage_a(
                default_backend,
                SandboxStageAOptions(
                    run_id="run-ext",
                    execution_id="exec-bad",
                    snapshot_id="snap-1",
                    task_id="t-1",
                    agent_argv=("true",),
                    image="python:3.11.5-slim",
                ),
                admission=bad_adm,
            )
        )
    assert bad_adm.released_count == 1


def test_cleanup_isolation_reconcile_filter_and_routed_vault_bind(tmp_path: Any) -> None:
    class _FailingVault(_ExternalLeaseProvider):
        def revoke_lease(self, lease_token: str) -> MeteringReceipt:
            del lease_token
            raise RuntimeError("vault revoke boom")

    class _CountingAdmission:
        def __init__(self) -> None:
            self.released: list[str] = []

        async def acquire(self, spec: SandboxSpec, *, queue_timeout_sec: float | None = None) -> PlacementTicket:
            del spec, queue_timeout_sec
            return PlacementTicket(ticket_id="t-clean-1", vault_endpoint="http://127.0.0.1:9")

        async def release(self, ticket: PlacementTicket) -> None:
            self.released.append(ticket.ticket_id)

    # 1. Lease revoke failure does not skip destroy() or admission.release() in SandboxRunner or run_sandbox_stage_a
    adm = _CountingAdmission()
    backend_runner = _InMemoryRoutedBackend(backend_type="local_x")
    runner = SandboxRunner(backend_runner, _InMemoryLedgerStore(), vault=_FailingVault(), admission=adm)
    with pytest.raises(RuntimeError, match="vault revoke boom"):
        asyncio.run(
            runner.execute(
                SandboxRunRequest(
                    run_id="run-c",
                    execution_id="exec-c1",
                    argv=("echo", "ok"),
                    network_mode="egress-gateway",
                )
            )
        )
    assert len(backend_runner.destroyed_ids) == 1
    assert adm.released == ["t-clean-1"]

    backend_stage_a = _InMemoryRoutedBackend(
        backend_type="local_x",
        destroy_error=RuntimeError("destroy boom"),
    )
    with pytest.raises(RuntimeError, match="destroy boom"):
        asyncio.run(
            run_sandbox_stage_a(
                backend_stage_a,
                SandboxStageAOptions(
                    run_id="run-c",
                    execution_id="exec-c2",
                    snapshot_id="snap-c",
                    task_id="t-c",
                    agent_argv=("echo", "ok"),
                    image="python:3.11.5-slim",
                ),
                ledger=_InMemoryLedgerStore(),
                admission=adm,
            )
        )
    assert adm.released == ["t-clean-1", "t-clean-1"]

    # 2. reconcile() destroys only handles owned by self._backend's backend_type
    reconcile_backend = _InMemoryRoutedBackend(backend_type="local_x")
    reconcile_ledger = _InMemoryLedgerStore()
    reconcile_ledger.register_intent(
        ExecutionRecord(
            run_id="r-rec",
            execution_id="exec-foreign",
            role="candidate",
            request_digest="d1",
            deadline_at=1.0,
            state=ExecutionState.RUNNING,
            backend_type="other_k8s",
            handle_id="h-foreign",
        )
    )
    reconcile_ledger.register_intent(
        ExecutionRecord(
            run_id="r-rec",
            execution_id="exec-local",
            role="candidate",
            request_digest="d2",
            deadline_at=1.0,
            state=ExecutionState.RUNNING,
            backend_type="local_x",
            handle_id="h-local",
        )
    )
    reconcile_backend._trees["h-local"] = {}
    reconciled = asyncio.run(SandboxRunner(reconcile_backend, reconcile_ledger).reconcile(now=10.0))
    assert reconciled == ["exec-local"]
    assert reconcile_backend.destroyed_ids == ["h-local"]

    # 3. Non-local admission defaults local EgressVaultServer bind host to 0.0.0.0 even on loopback backend
    loopback_backend = _InMemoryRoutedBackend(backend_type="os_light", vault_reachability="loopback")
    cfg = resolve_sandbox_environment({"backend": "os_light", "network": "egress-gateway"})
    with managed_sandbox_session(
        cfg,
        ledger_path=tmp_path / "bind.sqlite3",
        backend=loopback_backend,
        admission=adm,
    ) as session:
        assert session.vault is not None
        assert getattr(session.vault, "_bind_host", None) == "0.0.0.0"


def test_sandbox_environment_and_external_control_plane_spi_ownership(tmp_path: Any) -> None:
    cfg = resolve_sandbox_environment(
        {
            "backend": "os_light",
            "admission": "local",
            "admission_options": {"pool": "default"},
        }
    )
    assert cfg.admission == "local"
    assert cfg.admission_options == {"pool": "default"}

    with pytest.raises(ValueError, match="admission_options"):
        resolve_sandbox_environment({"admission_options": "invalid"})

    backend = _InMemoryRoutedBackend()
    ext_ledger = _InMemoryLedgerStore()
    ext_vault = _ExternalLeaseProvider()
    assert isinstance(ext_ledger, LedgerStore)
    assert isinstance(ext_vault, LeaseProvider)

    cfg_local = resolve_sandbox_environment({"backend": "os_light", "admission": "local"})
    with managed_sandbox_session(
        cfg_local,
        ledger_path=tmp_path / "unused.sqlite3",
        backend=backend,
        ledger=ext_ledger,
        vault=ext_vault,
    ) as session:
        assert session.ledger is ext_ledger
        assert session.vault is ext_vault
        assert isinstance(session.admission, LocalDirectAdmission)

    # Externally owned control-plane services must NOT be stopped/closed by session exit.
    assert ext_ledger.closed is False
    assert ext_vault.stopped is False


@pytest.mark.parametrize(
    ("handoff_mode", "handoff_error", "expected_retryable"),
    [
        ("snapshot", TimeoutError("commit timed out"), True),
        ("bundle", SandboxError("bad archive"), False),
    ],
)
def test_stage_a_handoff_failure_preserves_token_usage_and_cleans_up(
    handoff_mode: str,
    handoff_error: Exception,
    expected_retryable: bool,
) -> None:
    class _FailingSnapshotBackend(_SnapshotRoutedBackend):
        async def snapshot(self, handle_id: str) -> str:
            del handle_id
            raise handoff_error

    class _FailingBundleBackend(_InMemoryRoutedBackend):
        async def copy_out(self, handle_id: str, paths: Any) -> tuple[bytes, dict[str, Any]]:
            del handle_id, paths
            raise handoff_error

    class _TrackingAdmission:
        def __init__(self) -> None:
            self.released: list[str] = []

        async def acquire(self, spec: SandboxSpec, *, queue_timeout_sec: float | None = None) -> PlacementTicket:
            del spec, queue_timeout_sec
            return PlacementTicket(ticket_id="ticket-handoff", node_id="node-1")

        async def release(self, ticket: PlacementTicket) -> None:
            self.released.append(ticket.ticket_id)

    backend = _FailingSnapshotBackend() if handoff_mode == "snapshot" else _FailingBundleBackend()
    vault = _ExternalLeaseProvider()
    ledger = _InMemoryLedgerStore()
    admission = _TrackingAdmission()

    with pytest.raises(SandboxHandoffError) as exc_info:
        asyncio.run(
            run_sandbox_stage_a(
                backend,
                SandboxStageAOptions(
                    run_id="run-ext",
                    execution_id="exec-handoff",
                    snapshot_id="snap-h",
                    task_id="task-h",
                    agent_argv=("echo", "ok"),
                    image="python:3.11.5-slim",
                    handoff_mode=handoff_mode,  # type: ignore[arg-type]
                    candidate_network_mode="egress-gateway",
                    upstream_model="demo-model",
                ),
                vault=vault,
                ledger=ledger,
                admission=admission,
            )
        )

    err = exc_info.value
    assert err.handoff_mode == handoff_mode
    assert err.retryable is expected_retryable
    assert err.cleanup_confirmed is True
    assert err.exec_result is not None and err.exec_result.exit_code == 0
    assert err.metering_receipt is not None and err.metering_receipt.physical_calls == 1
    assert err.token_usage is not None
    assert err.token_usage["model"] == "demo-model"
    assert err.token_usage["usage"] == {"input_tokens": 10, "output_tokens": 5}
    assert len(backend.destroyed_ids) == 1
    assert admission.released == ["ticket-handoff"]
