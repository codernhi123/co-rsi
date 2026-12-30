# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for SandboxRunner, BackendRegistry, RemoteBrokerBackend, and sandbox_environment."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import tarfile
from pathlib import Path
from typing import Any

import pytest

from corsi.application.sandbox_environment import managed_sandbox_session, resolve_sandbox_environment
from corsi.substrate.sandbox import backends as backends_mod
from corsi.substrate.sandbox import execute
from corsi.substrate.sandbox.backends import (
    BackendRegistry,
    MountSpec,
    RemoteBrokerBackend,
    SandboxSpec,
    SandboxUnavailableError,
    build_bwrap_argv,
    build_bwrap_egress_bridge_argv,
)
from corsi.substrate.sandbox.backends.bwrap_linux import BwrapLinuxBackend, compile_seccomp_bpf
from corsi.substrate.sandbox.backends.docker_backend import DockerSandboxBackend
from corsi.substrate.sandbox.backends.protocol import BackendCapabilities, ExecResult, IsolationLevel
from corsi.substrate.sandbox.backends.seatbelt_darwin import SeatbeltDarwinBackend, build_sbpl_profile
from corsi.substrate.sandbox.control import (
    AgentRuntimeSpec,
    ExecutionLedger,
    HostMailbox,
    SandboxRunner,
    SandboxRunRequest,
)
from corsi.substrate.sandbox.egress import EgressVaultServer
from corsi.substrate.sandbox.errors import SandboxError
from corsi.substrate.sandbox.payload import extract_tar_to_bytes_map, pack_relative_tar
from corsi.substrate.sandbox.target_runner import SandboxStageAOptions, run_sandbox_stage_a
from tests.unit_tests.substrate.sandbox.test_docker_backend import _MockDockerEngine

pytestmark = pytest.mark.unit


class _InMemoryBackend:
    def __init__(
        self,
        *,
        fail_exec: bool = False,
        available_level: IsolationLevel = "runc",
        backend_type: str = "in_memory_test",
    ) -> None:
        self.fail_exec = fail_exec
        self.available_level = available_level
        self.backend_type = backend_type
        self.specs: list[SandboxSpec] = []
        self.destroyed: list[str] = []
        self._files: dict[str, dict[str, bytes]] = {}
        self._counter = 0

    async def preflight(self, required_level: IsolationLevel) -> None:
        if required_level != self.available_level:
            raise SandboxUnavailableError(f"Only {self.available_level} available")

    def capabilities(self) -> BackendCapabilities:
        return BackendCapabilities(
            backend_type=self.backend_type,
            isolation_level=self.available_level,
            supports_offline_nic_removal=True,
            supports_cgroup_v2_memory_current=False,
            supports_snapshot_resume=False,
            supports_enforced_egress_gateway=True,
            supports_host_bind_mounts=True,
        )

    async def create(self, spec: SandboxSpec) -> str:
        self._counter += 1
        hid = f"mem-{self._counter}"
        self.specs.append(spec)
        self._files[hid] = {}
        return hid

    async def copy_in(self, handle_id: str, tar_stream: bytes, dest_dir: str) -> None:
        del dest_dir
        with tarfile.open(fileobj=io.BytesIO(tar_stream), mode="r:*") as tf:
            for m in tf:
                if m.isfile():
                    fobj = tf.extractfile(m)
                    assert fobj is not None
                    self._files[handle_id][m.name.lstrip("./")] = fobj.read()

    async def exec(
        self,
        handle_id: str,
        argv: Any,
        *,
        command_id: str,
        timeout_sec: float,
        no_change_timeout_sec: float | None = None,
    ) -> ExecResult:
        del timeout_sec, no_change_timeout_sec
        if self.fail_exec:
            raise RuntimeError("boom inside exec")
        self._files[handle_id]["out/result.txt"] = f"ran:{' '.join(argv)}".encode()
        return ExecResult(
            command_id=command_id,
            exit_code=0,
            stdout="done",
            stderr="",
            duration_ms=5,
            peak_memory_bytes=None,
            timed_out=False,
        )

    async def copy_out(self, handle_id: str, paths: Any) -> tuple[bytes, dict]:
        selected = {p: self._files[handle_id][p] for p in paths if p in self._files.get(handle_id, {})}
        return pack_relative_tar(selected), {"files": list(selected)}

    async def destroy(self, handle_id: str) -> bool:
        self.destroyed.append(handle_id)
        self._files.pop(handle_id, None)
        return True


def test_sandbox_runner_lifecycle_cleanup_and_reconcile(tmp_path: Path) -> None:
    ledger = ExecutionLedger(tmp_path / "ledger.sqlite3")
    backend = _InMemoryBackend()
    try:
        with EgressVaultServer() as vault:
            runner = SandboxRunner(backend, ledger, vault=vault)
            req = SandboxRunRequest(
                run_id="run-v2",
                execution_id="exec-ok",
                argv=("echo", "hello"),
                isolation_level="runc",
                network_mode="egress-gateway",
                files={"input.txt": b"abc"},
                result_paths=("out/result.txt",),
            )
            outcome = asyncio.run(runner.execute(req))
            assert outcome.cleanup_confirmed is True
            assert outcome.audit_saved is True
            assert outcome.result_files.get("out/result.txt") == b"ran:echo hello"
            assert backend.destroyed == ["mem-1"]
            assert backend.specs[0].egress_endpoint == vault.endpoint
            assert backend.specs[0].egress_token is not None
            # Lease was revoked automatically upon completion.
            assert outcome.metering_receipt is not None
            assert vault.receipt(backend.specs[0].egress_token).physical_calls == 0

            # Exception during exec still triggers cleanup and lease revocation.
            fail_backend = _InMemoryBackend(fail_exec=True)
            fail_runner = SandboxRunner(fail_backend, ledger, vault=vault)
            with pytest.raises(RuntimeError, match="boom"):
                asyncio.run(
                    fail_runner.execute(
                        SandboxRunRequest(
                            run_id="run-v2",
                            execution_id="exec-fail",
                            argv=("bad",),
                            network_mode="egress-gateway",
                        )
                    )
                )
            assert fail_backend.destroyed == ["mem-1"]

            # run_agent with arbitrary AgentRuntimeSpec builds clean request.
            agent_spec = AgentRuntimeSpec(
                name="opencode",
                image="ghcr.io/example/opencode:latest",
                command=("opencode", "run"),
                wire_api="chat",
                result_paths=("out/result.txt",),
            )
            agent_outcome = asyncio.run(
                runner.run_agent(agent_spec, run_id="run-v2", execution_id="exec-agent", network_mode="no-network")
            )
            assert agent_outcome.cleanup_confirmed is True
            assert backend.specs[-1].image == "ghcr.io/example/opencode:latest"
    finally:
        ledger.close()


def test_sandbox_runner_reconcile_sweeps_dangling_expired_executions(tmp_path: Path) -> None:
    from corsi.substrate.sandbox.backends.protocol import ExecutionRecord, ExecutionState

    ledger = ExecutionLedger(tmp_path / "reconcile.sqlite3")
    backend = _InMemoryBackend()
    try:
        ledger.register_intent(
            ExecutionRecord(
                run_id="r1",
                execution_id="e-old",
                role="candidate",
                request_digest="d1",
                deadline_at=10.0,
                state=ExecutionState.PENDING_CREATE,
                backend_type="in_memory_test",
                isolation_level="runc",
            )
        )
        ledger.transition("r1", "e-old", ExecutionState.RUNNING, handle_id="dangling-1")
        runner = SandboxRunner(backend, ledger)
        swept = asyncio.run(runner.reconcile(now=100.0))
        assert swept == ["e-old"]
        assert backend.destroyed == ["dangling-1"]
        rec = ledger.get("r1", "e-old")
        assert rec is not None and rec.cleanup_confirmed is True
    finally:
        ledger.close()


def test_backend_registry_plugins_and_fail_closed() -> None:
    registry = BackendRegistry()
    registry.register("mem", lambda **kw: _InMemoryBackend(**kw))
    inst = registry.create("mem", available_level="runsc")
    assert inst.capabilities().isolation_level == "runsc"

    # Load via module:attr import path.
    loaded = registry.create("tests.unit_tests.substrate.sandbox.test_sandbox_runner_and_registry:_InMemoryBackend")
    assert loaded.capabilities().backend_type == "in_memory_test"

    with pytest.raises(SandboxUnavailableError, match="Unknown sandbox backend"):
        registry.create("missing-backend")

    with pytest.raises(SandboxUnavailableError):
        asyncio.run(inst.preflight("runc"))


def test_stage_a_command_uses_docker_vault_and_workspace() -> None:
    engine = _MockDockerEngine()
    backend = DockerSandboxBackend(engine=engine, run_probe=False)
    options = SandboxStageAOptions(
        run_id="run",
        execution_id="exec",
        snapshot_id="snapshot",
        task_id="task",
        agent_argv=("/opt/jiuwenswarm/run-sandbox",),
        image="office:test",
        candidate_network_mode="egress-gateway",
        handoff_mode="bundle",
        collect_paths=(),
        upstream_model="office-model",
        upstream_api_key="host-only-test-key",
        upstream_base_url="https://upstream.invalid/v1",
        instruction="create a document",
        agent_files={"prompts/system.md": b"system"},
    )
    with EgressVaultServer() as vault:
        result = asyncio.run(run_sandbox_stage_a(backend, options, vault=vault))
        authority = f"host.docker.internal:{vault.port}"
    body = next(data for _, path, data in engine.calls if path.startswith("/containers/create"))
    env = dict(item.split("=", 1) for item in body["Env"])
    assert env["OPENAI_MODEL"] == "office-model"
    assert env["OPENAI_BASE_URL"] == f"http://{authority}/v1"
    assert env["NO_PROXY"] == env["no_proxy"] == authority
    assert env["OPENAI_API_KEY"] == env["CORSI_EGRESS_TOKEN"] != ""
    assert "host-only-test-key" not in str(engine.calls)
    assert "upstream.invalid" not in str(engine.calls)
    assert body["WorkingDir"] == "/workspace"
    assert any(data["Cmd"] == list(options.agent_argv) for _, path, data in engine.calls if path.endswith("/exec"))
    path, archive = engine.copied_in[-1]
    assert path.endswith("?path=/workspace")
    assert extract_tar_to_bytes_map(archive) == {
        "instruction.md": b"create a document",
        "prompts/system.md": b"system",
    }
    assert result.cleanup_confirmed
    assert result.metering_receipt is not None and result.metering_receipt.physical_calls == 0


def test_docker_blackbox_image_mounts_and_egress_env() -> None:
    engine = _MockDockerEngine()
    backend = DockerSandboxBackend(engine=engine, run_probe=False)
    spec = SandboxSpec(
        run_id="r1",
        execution_id="e1",
        role="candidate",
        isolation_level="runc",
        network_mode="egress-gateway",
        cpu_quota_cores=1,
        memory_limit_bytes=256 * 1024 * 1024,
        image="ghcr.io/community/harbor-task:1.2.3",
        working_dir="/work",
        mounts=(MountSpec(source="/tmp/src", target="/project", read_only=True, kind="bind"),),
        egress_endpoint="http://host.docker.internal:18080",
        egress_token="corsi-lease-tok123",
    )
    hid = asyncio.run(backend.create(spec))
    create_calls = [c for c in engine.calls if c[0] == "POST" and c[1].startswith("/containers/create")]
    assert len(create_calls) == 1
    body = create_calls[0][2]
    assert body.get("Image") == "ghcr.io/community/harbor-task:1.2.3"
    assert body.get("WorkingDir") == "/work"
    env_list = body.get("Env", [])
    assert "HTTP_PROXY=http://host.docker.internal:18080" in env_list
    assert "OPENAI_BASE_URL=http://host.docker.internal:18080/v1" in env_list
    assert "OPENAI_API_KEY=corsi-lease-tok123" in env_list
    host_cfg = body.get("HostConfig", {})
    assert "host.docker.internal:host-gateway" in host_cfg.get("ExtraHosts", [])
    assert {"Type": "bind", "Source": "/tmp/src", "Target": "/project", "ReadOnly": True} in host_cfg.get("Mounts", [])
    assert asyncio.run(backend.destroy(hid)) is True


def test_bwrap_mounts_egress_bridge_and_default_fail_closed(tmp_path: Path) -> None:
    spec = SandboxSpec(
        run_id="r1",
        execution_id="e1",
        role="candidate",
        isolation_level="os_light",
        network_mode="no-network",
        cpu_quota_cores=1,
        memory_limit_bytes=64 * 1024 * 1024,
        mounts=(MountSpec(source="/opt/ro", target="/ro", read_only=True, kind="bind"),),
    )
    argv = build_bwrap_argv(spec, tmp_path, ["/bin/sh", "-c", "echo hi"])
    assert "--ro-bind" in argv and "/ro" in argv and "--unshare-net" in argv

    bridged = build_bwrap_egress_bridge_argv(
        spec,
        tmp_path,
        ["/bin/sh", "-c", "echo hi"],
        uds_path="/tmp/egress.sock",
        listen_port=18081,
    )
    assert "--unshare-net" in bridged
    assert "/tmp/egress.sock" in bridged

    fake_bwrap = tmp_path / "bwrap"
    fake_bwrap.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    backend = BwrapLinuxBackend(bwrap_bin=str(fake_bwrap), platform="linux")
    egress_spec = SandboxSpec(
        run_id="r1",
        execution_id="e2",
        role="candidate",
        isolation_level="os_light",
        network_mode="egress-gateway",
        cpu_quota_cores=1,
        memory_limit_bytes=64 * 1024 * 1024,
    )
    with pytest.raises(SandboxUnavailableError):
        asyncio.run(backend.create(egress_spec))


def test_remote_broker_backend_adapts_broker_client() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    class _FakeBrokerClient:
        def health(self) -> dict[str, Any]:
            return {"ok": True}

        def call(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
            calls.append((action, payload))
            if action == "wait":
                return {
                    "result": {
                        "exit_code": 0,
                        "stdout": base64.b64encode(b"remote-ok").decode("ascii"),
                        "stderr": "",
                        "timed_out": False,
                        "files": {"out.txt": base64.b64encode(b"42").decode("ascii")},
                    }
                }
            if action == "delete":
                return {"cleanup_confirmed": True}
            return {"ok": True}

    backend = RemoteBrokerBackend(client=_FakeBrokerClient(), gateway_ref="gw-1")  # type: ignore[arg-type]
    asyncio.run(backend.preflight("runc"))
    spec = SandboxSpec(
        run_id="r1",
        execution_id="e1",
        role="candidate",
        isolation_level="runc",
        network_mode="no-network",
        cpu_quota_cores=1,
        memory_limit_bytes=256 * 1024 * 1024,
        image="ghcr.io/task:v1",
    )
    hid = asyncio.run(backend.create(spec))
    res = asyncio.run(backend.exec(hid, ["echo", "hi"], command_id="c1", timeout_sec=5.0))
    assert res.exit_code == 0 and res.stdout == "remote-ok"
    tar_bytes, _ = asyncio.run(backend.copy_out(hid, ["out.txt"]))
    assert b"out.txt" in tar_bytes
    assert asyncio.run(backend.destroy(hid)) is True
    assert [c[0] for c in calls] == ["create", "start", "wait", "delete"]


def test_host_mailbox_bounds_sequence_and_idempotent_replay() -> None:
    calls = 0

    def _handler(raw: bytes) -> bytes:
        nonlocal calls
        calls += 1
        data = json.loads(raw.decode("utf-8"))
        return json.dumps({"echo": data.get("q")}).encode("utf-8")

    mailbox = HostMailbox(_handler)
    r1 = mailbox.exchange("run-1", "exec-1", 1, {"q": "hello"})
    r1_replay = mailbox.exchange("run-1", "exec-1", 1, {"q": "hello"})
    assert r1 == r1_replay and calls == 1

    with pytest.raises(ValueError, match="Conflicting"):
        mailbox.exchange("run-1", "exec-1", 1, {"q": "tampered"})
    with pytest.raises(ValueError, match="Expected mailbox sequence 2"):
        mailbox.exchange("run-1", "exec-1", 3, {"q": "skip"})
    with pytest.raises(ValueError, match="exceeds"):
        mailbox.exchange("run-1", "exec-1", 2, b"x" * (16 * 1024 + 1))


def test_resolve_sandbox_environment_modes_and_audited_guard(tmp_path: Path) -> None:
    cfg_light = resolve_sandbox_environment({"backend": "os_light", "network": "no-network"})
    assert cfg_light.isolation_level == "os_light" and cfg_light.network == "no-network"

    cfg_container = resolve_sandbox_environment(
        {
            "backend": "docker",
            "runtime": "runsc",
            "allow_loopback_model": True,
            "dev_mount_source": True,
        },
        source_root=tmp_path,
    )
    assert cfg_container.isolation_level == "runsc"
    assert len(cfg_container.dev_mounts()) == 1

    with pytest.raises(ValueError, match="forbids dev fast-lane flags"):
        resolve_sandbox_environment(
            {"backend": "remote_broker", "image_policy": "audited", "allow_loopback_model": True}
        )


def test_sandbox_runner_fail_closed_reentry_docker_endpoint_and_mailbox_guard(tmp_path: Path) -> None:
    assert not hasattr(backends_mod, "AgentRuntimeSpec")
    ledger = ExecutionLedger(tmp_path / "guards.sqlite3")
    try:
        # 1. Fail closed if egress-gateway requested without active EgressVaultServer.
        no_vault_runner = SandboxRunner(_InMemoryBackend(), ledger, vault=None)
        with pytest.raises(SandboxUnavailableError, match="requires an active EgressVaultServer"):
            asyncio.run(
                no_vault_runner.execute(
                    SandboxRunRequest(run_id="r", execution_id="e1", argv=("echo",), network_mode="egress-gateway")
                )
            )

        with EgressVaultServer() as vault:
            # 2. Docker backend receives container_endpoint (host.docker.internal), OS-light gets 127.0.0.1.
            docker_mem = _InMemoryBackend(backend_type="docker_runc")
            docker_runner = SandboxRunner(docker_mem, ledger, vault=vault)
            req = SandboxRunRequest(
                run_id="r",
                execution_id="e-doc",
                argv=("echo",),
                network_mode="egress-gateway",
                result_paths=("out/result.txt",),
            )
            outcome = asyncio.run(docker_runner.execute(req))
            assert outcome.cleanup_confirmed is True
            assert docker_mem.specs[0].egress_endpoint == vault.container_endpoint
            assert docker_mem.specs[0].result_paths == ("out/result.txt",)

            # 3. Duplicate execution identity already CLEANUP_CONFIRMED is rejected cleanly.
            with pytest.raises(SandboxError, match="CLEANUP_CONFIRMED"):
                asyncio.run(docker_runner.execute(req))

            # 4. AgentRuntimeSpec with needs_mailbox=True fails closed without HostMailbox.
            agent_needs_mb = AgentRuntimeSpec(
                name="agent-mb",
                command=("run",),
                needs_mailbox=True,
            )
            with pytest.raises(ValueError, match="requires a configured HostMailbox"):
                asyncio.run(
                    docker_runner.run_agent(
                        agent_needs_mb,
                        run_id="r",
                        execution_id="e-mb",
                        network_mode="no-network",
                    )
                )
    finally:
        ledger.close()


def test_remote_broker_forwards_result_paths_and_seatbelt_bwrap_mount_contracts(tmp_path: Path) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    class _FakeClient:
        def health(self) -> dict[str, Any]:
            return {"ok": True}

        def call(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
            calls.append((action, payload))
            if action == "wait":
                return {"result": {"exit_code": 0, "stdout": "", "stderr": "", "timed_out": False, "files": {}}}
            if action == "delete":
                return {"cleanup_confirmed": True}
            return {"ok": True}

    rb = RemoteBrokerBackend(client=_FakeClient())  # type: ignore[arg-type]
    spec = SandboxSpec(
        run_id="r1",
        execution_id="e1",
        role="candidate",
        isolation_level="runc",
        network_mode="no-network",
        cpu_quota_cores=1,
        memory_limit_bytes=64 * 1024 * 1024,
        result_paths=("artifacts/patch.diff",),
    )
    hid = asyncio.run(rb.create(spec))
    asyncio.run(rb.exec(hid, ["echo"], command_id="c1", timeout_sec=5.0))
    create_payload = next(p for a, p in calls if a == "create")
    assert create_payload.get("result_paths") == ["artifacts/patch.diff"]

    # SeatbeltDarwinBackend accepts read-only bind mounts and fails closed on writable/volume mounts.
    sb = SeatbeltDarwinBackend(platform="darwin", verify_exec_probe=lambda: True)
    ro_spec = SandboxSpec(
        run_id="r1",
        execution_id="e-sb-ro",
        role="candidate",
        isolation_level="os_light",
        network_mode="no-network",
        cpu_quota_cores=1,
        memory_limit_bytes=64 * 1024 * 1024,
        mounts=(MountSpec(source=str(tmp_path), target="/ro", read_only=True, kind="bind"),),
    )
    ro_hid = asyncio.run(sb.create(ro_spec))
    assert asyncio.run(sb.destroy(ro_hid)) is True
    assert str(tmp_path.resolve()) in build_sbpl_profile(
        tmp_path, network_mode="no-network", extra_read_paths=[str(tmp_path)]
    )

    rw_spec = SandboxSpec(
        run_id="r1",
        execution_id="e-sb-rw",
        role="candidate",
        isolation_level="os_light",
        network_mode="no-network",
        cpu_quota_cores=1,
        memory_limit_bytes=64 * 1024 * 1024,
        mounts=(MountSpec(source=str(tmp_path), target="/rw", read_only=False, kind="bind"),),
    )
    with pytest.raises(SandboxUnavailableError, match="read-only bind mounts"):
        asyncio.run(sb.create(rw_spec))

    # BwrapLinuxBackend: enable_socat_egress=True without UDS path stays consistent & seccomp allow_af_unix works.
    fake_bwrap = tmp_path / "bwrap"
    fake_bwrap.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    bwrap_no_uds = BwrapLinuxBackend(bwrap_bin=str(fake_bwrap), platform="linux", enable_socat_egress=True)
    assert bwrap_no_uds.capabilities().supports_enforced_egress_gateway is False
    bpf_strict = compile_seccomp_bpf("x86_64", allow_af_unix=False)
    bpf_bridge = compile_seccomp_bpf("x86_64", allow_af_unix=True)
    assert len(bpf_bridge) > 0 and len(bpf_bridge) < len(bpf_strict)


def test_managed_sandbox_session_shares_vault_and_ledger_and_experiment_validates_sandbox(tmp_path: Path) -> None:
    import time

    import yaml

    from corsi.application.experiment import ExperimentError, load_experiment
    from tests.unit_tests.run.experiment_profiles import write_experiment_profile

    cfg = resolve_sandbox_environment({"backend": "docker", "network": "egress-gateway"})
    mem_backend = _InMemoryBackend(available_level="runc", backend_type="docker_runc")
    ledger_path = tmp_path / "shared.sqlite3"
    with managed_sandbox_session(cfg, ledger_path=ledger_path, backend=mem_backend, vault_host="127.0.0.1") as session:
        res1 = execute(
            {
                "profile": "managed",
                "run_id": "run-shared",
                "task_id": "t1",
                "execution_id": "e1",
                "deadline": time.time() + 30.0,
                "argv": ["echo", "1"],
                "files": {},
                "result_paths": ["out/result.txt"],
            }
        )
        res2 = execute(
            {
                "profile": "managed",
                "run_id": "run-shared",
                "task_id": "t1",
                "execution_id": "e2",
                "deadline": time.time() + 30.0,
                "argv": ["echo", "2"],
                "files": {},
                "result_paths": ["out/result.txt"],
            }
        )
        assert res1["cleanup_confirmed"] is True and res2["cleanup_confirmed"] is True
        # Both executions shared the same Vault endpoint port and the same WAL ledger.
        assert mem_backend.specs[0].egress_endpoint == mem_backend.specs[1].egress_endpoint
        assert session.ledger.get("run-shared", "e1") is not None
        assert session.ledger.get("run-shared", "e2") is not None

    # experiment.py top-level sandbox: validation
    exp_path = write_experiment_profile(tmp_path / "exp-sandbox.yaml", "searchqa")
    doc = yaml.safe_load(exp_path.read_text())
    doc["sandbox"] = {"backend": "docker", "runtime": "runc", "image_policy": "standard"}
    exp_path.write_text(yaml.safe_dump(doc))
    loaded = load_experiment(exp_path)
    assert loaded["config"]["sandbox"]["backend"] == "docker"

    doc["sandbox"] = {"backend": "docker", "image_policy": "audited", "allow_loopback_model": True}
    exp_path.write_text(yaml.safe_dump(doc))
    with pytest.raises(ExperimentError, match="forbids dev fast-lane flags"):
        load_experiment(exp_path)


def test_docker_default_level_dev_mounts_standalone_bind_and_experiment_run_wiring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    import yaml

    import corsi.adapters.target.lifecycle as lifecycle
    import corsi.application.experiment_run as experiment_run
    import corsi.kernel.state.run as run_format
    import corsi.substrate.sandbox as sandbox_mod
    from corsi.substrate.sandbox.backends import resolve_backend
    from corsi.substrate.sandbox.control import active_sandbox_session
    from tests.unit_tests.run.experiment_profiles import write_experiment_profile

    # 1) resolve_backend & managed_sandbox_session propagate default_level="runsc" before preflight
    resolved_runsc = resolve_backend("runsc")
    assert resolved_runsc.capabilities().backend_type == "docker_runsc"

    cfg_runsc = resolve_sandbox_environment(
        {"backend": "docker", "runtime": "runsc", "network": "no-network", "dev_mount_source": True},
        source_root=tmp_path,
    )
    with managed_sandbox_session(cfg_runsc, ledger_path=tmp_path / "runsc-ledger.sqlite3") as session_runsc:
        assert session_runsc.backend.capabilities().backend_type == "docker_runsc"

    # 2) dev_mounts() is forwarded automatically when reusing managed_sandbox_session
    cfg_dev = resolve_sandbox_environment(
        {"backend": "docker", "runtime": "runc", "network": "no-network", "dev_mount_source": True},
        source_root=tmp_path,
    )
    mem_backend = _InMemoryBackend(available_level="runc", backend_type="docker_runc")
    with managed_sandbox_session(cfg_dev, ledger_path=tmp_path / "dev-ledger.sqlite3", backend=mem_backend):
        execute(
            {
                "profile": "managed",
                "run_id": "run-dev",
                "task_id": "t-dev",
                "execution_id": "e-dev",
                "deadline": time.time() + 30.0,
                "argv": ["echo", "hi"],
                "files": {},
                "result_paths": [],
            }
        )
        assert mem_backend.specs[0].mounts == cfg_dev.dev_mounts()

    # 3) standalone _execute_managed binds Vault to 0.0.0.0 for docker_* backends
    docker_mem = _InMemoryBackend(available_level="runc", backend_type="docker_runc")
    bound_hosts: list[str] = []
    real_vault_cls = sandbox_mod.EgressVaultServer

    class _SpyVault(real_vault_cls):
        def __init__(self, *, host: str = "127.0.0.1", port: int = 0, **kwargs: Any) -> None:
            bound_hosts.append(host)
            super().__init__(host=host, port=port, **kwargs)

    monkeypatch.setattr(sandbox_mod, "create_backend", lambda name, **opts: docker_mem)
    monkeypatch.setattr(sandbox_mod, "EgressVaultServer", _SpyVault)
    standalone_res = execute(
        {
            "profile": "managed",
            "backend": "docker",
            "runtime": "runc",
            "network_mode": "egress-gateway",
            "run_id": "run-standalone",
            "task_id": "t-standalone",
            "execution_id": "e-standalone",
            "deadline": time.time() + 30.0,
            "argv": ["echo", "ok"],
            "files": {},
            "result_paths": [],
        },
        directory=tmp_path / "standalone",
    )
    assert standalone_res["cleanup_confirmed"] is True
    assert bound_hosts == ["0.0.0.0"]
    assert docker_mem.specs[0].egress_endpoint is not None
    assert "host.docker.internal" in docker_mem.specs[0].egress_endpoint

    # 4) experiment_run.execute activates managed_sandbox_session when sandbox: is configured
    exp_path = write_experiment_profile(tmp_path / "exp-run-wiring.yaml", "searchqa")
    doc = yaml.safe_load(exp_path.read_text())
    doc["sandbox"] = {"backend": "docker", "runtime": "runsc", "network": "no-network"}
    exp_path.write_text(yaml.safe_dump(doc))

    observed_sessions: list[tuple[str, str] | None] = []

    class _FakeRunCtx:
        def __init__(self, resume: bool) -> None:
            self._resume = resume

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_exc: Any) -> None:
            return None

        def run(self, **_recovery: Any) -> dict[str, Any]:
            sess = active_sandbox_session()
            observed_sessions.append(
                None if sess is None else (sess.backend_name, sess.backend.capabilities().backend_type)
            )
            return {"selected_version": "v0"}

    monkeypatch.setattr(
        run_format,
        "open_preflighted_run",
        lambda *_args, resume=False, **_kwargs: _FakeRunCtx(resume),
    )
    monkeypatch.setattr(
        experiment_run,
        "effective_experiment_config",
        lambda cfg, _action: cfg,
    )
    import corsi.application.native_methods as native_methods

    monkeypatch.setattr(native_methods, "preflight", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(native_methods, "audit_eligible", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(native_methods, "completed", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(experiment_run, "_prepare", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("corsi.application.doctor.environment_checks", lambda *_args, **_kwargs: [])
    monkeypatch.setattr("corsi.kernel.dispatch.preflight.environment_checks", lambda *_args, **_kwargs: [])
    monkeypatch.setattr("corsi.adapters.benchmark.swebench.reference.broker_readiness", lambda *_args, **_kwargs: [])
    # The fake run creates no snapshots. Lifecycle hooks already captured their predicates at import.
    monkeypatch.setattr(lifecycle, "requires_final_audit", lambda directory, result: False)

    out_dir = tmp_path / "exp-run-dir"
    _view, rc = experiment_run.execute(out_dir, config=exp_path, offline=True)
    assert rc == 0
    assert observed_sessions == [("docker", "docker_runsc")]
    assert (out_dir / "sandbox_ledger.sqlite3").is_file()


def test_target_lifecycle_resolves_game_finish_hook_dynamically(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from corsi.adapters.target import lifecycle

    calls: list[tuple[Path, dict[str, Any]]] = []

    def _fake_selected_game(directory: Path, result: dict[str, Any]) -> bool:
        calls.append((directory, result))
        return False

    monkeypatch.setattr("corsi.adapters.target.games.finish.selected_game", _fake_selected_game)
    assert lifecycle.requires_final_audit(tmp_path, {"selected_version": "v0"}) is False
    assert calls == [(tmp_path, {"selected_version": "v0"})]
