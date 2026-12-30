# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for DockerSandboxBackend with mock DockerAPI engine."""

from __future__ import annotations

import asyncio
import io
import struct
import tarfile
import time
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from corsi.substrate.sandbox.backends.docker_backend import (
    DockerSandboxBackend,
    build_hardened_host_config,
    confirm_container_absent,
    kill_container_and_confirm,
    verify_docker_runtime,
)
from corsi.substrate.sandbox.backends.protocol import (
    CapacityProbeCapable,
    CopyOutRejected,
    SandboxSpec,
    SandboxUnavailableError,
    SnapshotCapable,
)
from corsi.substrate.sandbox.docker_api import DockerError, DockerResponseTooLarge
from corsi.substrate.telemetry.observation_stream import ObservationStream
from tests.support.sandbox_backend_contract import run_backend_contract_suite


def _frame(channel: int, payload: bytes) -> bytes:
    return struct.pack(">B3xI", channel, len(payload)) + payload


class _MockDockerEngine:
    def __init__(
        self,
        *,
        runtimes: dict[str, Any] | None = None,
        version: dict[str, Any] | None = None,
        exec_delay: float = 0.0,
        exec_exit_code: int = 0,
        exec_stdout: bytes = b"ok\n",
        exec_stderr: bytes = b"",
        keep_container_on_delete: bool = False,
        copy_out_archive: bytes | None = None,
        fail_on_info: bool = False,
        running_containers: list[dict[str, Any]] | None = None,
    ) -> None:
        self.runtimes = {"runc": {"path": "runc"}} if runtimes is None else runtimes
        self.version = {"Version": "26.1.0", "ApiVersion": "1.45"} if version is None else version
        self.exec_delay = exec_delay
        self.exec_exit_code = exec_exit_code
        self.exec_stdout = exec_stdout
        self.exec_stderr = exec_stderr
        self.keep_container_on_delete = keep_container_on_delete
        self.copy_out_archive = copy_out_archive
        self.fail_on_info = fail_on_info
        self.running_containers = running_containers

        self.calls: list[tuple[str, str, Any]] = []
        self.containers: dict[str, dict[str, Any]] = {}
        self.container_files: dict[str, dict[str, bytes]] = {}
        self.image_files: dict[str, dict[str, bytes]] = {}
        self.images: dict[str, dict[str, Any]] = {}
        self.networks: dict[str, dict[str, Any]] = {"bridge": {}, "none": {}, "host": {}}
        self.execs: dict[str, dict[str, Any]] = {}
        self.copied_in: list[tuple[str, bytes]] = []
        self.request_timeouts: list[float | None] = []

    def json(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        self.calls.append((method, path, body))
        if method == "GET" and path == "/info":
            if self.fail_on_info:
                raise OSError("docker daemon unreachable")
            return {
                "Runtimes": self.runtimes,
                "NCPU": 8,
                "MemTotal": 16 * 1024 * 1024 * 1024,
                "Name": "worker-01",
            }
        if method == "GET" and path == "/version":
            return self.version
        if method == "GET" and path.startswith("/containers/json"):
            if self.running_containers is not None:
                return list(self.running_containers)
            return [{"Id": cid} for cid, c in self.containers.items() if c.get("Running")]
        if method == "GET" and path.startswith("/networks/"):
            net_name = path.split("/networks/", 1)[1]
            if net_name not in self.networks:
                raise DockerError(404)
            return self.networks[net_name]
        if method == "POST" and path == "/networks/create":
            assert isinstance(body, dict) and "Name" in body
            self.networks[str(body["Name"])] = dict(body)
            return {"Id": f"net-{len(self.networks)}"}
        if method == "POST" and path.startswith("/containers/create"):
            cid = f"cid-{len(self.containers) + 1}"
            self.containers[cid] = {"Id": cid, "Config": body, "Running": False}
            img = (body or {}).get("Image")
            self.container_files[cid] = dict(self.image_files.get(str(img), {}))
            return {"Id": cid}
        if method == "POST" and path.endswith("/start") and path.startswith("/containers/"):
            cid = path.split("/")[2]
            self.containers[cid]["Running"] = True
            return {}
        if method == "POST" and path.endswith("/exec") and path.startswith("/containers/"):
            cid = path.split("/")[2]
            eid = f"eid-{len(self.execs) + 1}"
            self.execs[eid] = {"Id": eid, "ContainerId": cid, "Cfg": body}
            return {"Id": eid}
        if method == "GET" and path.startswith("/exec/") and path.endswith("/json"):
            return {"ExitCode": self.exec_exit_code, "Running": False}
        if method == "GET" and path.startswith("/containers/") and path.endswith("/json"):
            cid = path.split("/")[2]
            if cid not in self.containers:
                raise DockerError(404)
            return self.containers[cid]
        if method == "POST" and path.startswith("/commit?"):
            query = path.split("?", 1)[1]
            params = dict(item.split("=", 1) for item in query.split("&") if "=" in item)
            snap_ref = f"{params['repo']}:{params['tag']}"
            snap_id = f"sha256:snap-{len(self.images) + 1}"
            self.images[snap_ref] = {"Id": snap_id, "Body": body}
            cid = unquote(params.get("container", ""))
            self.image_files[snap_ref] = dict(self.container_files.get(cid, {}))
            return {"Id": snap_id}
        if method == "POST" and path.endswith("/kill"):
            cid = path.split("/")[2]
            if cid not in self.containers:
                raise DockerError(404)
            return {}
        raise AssertionError(f"Unexpected json call: {method} {path}")

    def request(
        self,
        method: str,
        path: str,
        body: bytes | dict[str, Any] | None = None,
        *,
        archive: bool = False,
        timeout: float | None = None,
    ) -> bytes:
        self.calls.append((method, path, body))
        self.request_timeouts.append(timeout)
        if method == "PUT" and "/archive" in path:
            assert archive is True
            assert isinstance(body, bytes)
            self.copied_in.append((path, body))
            cid = path.split("/")[2]
            target_map = self.container_files.setdefault(cid, {})
            try:
                with tarfile.open(fileobj=io.BytesIO(body), mode="r:*") as tf:
                    for member in tf:
                        if member.isfile():
                            fobj = tf.extractfile(member)
                            assert fobj is not None
                            target_map[member.name.lstrip("./")] = fobj.read()
            except tarfile.TarError:
                pass
            return b""
        if method == "POST" and path.startswith("/exec/") and path.endswith("/start"):
            if self.exec_delay > 0:
                time.sleep(self.exec_delay)
            eid = path.split("/")[2]
            exec_rec = self.execs.get(eid) or {}
            cid = str(exec_rec.get("ContainerId") or "")
            cmd = list((exec_rec.get("Cfg") or {}).get("Cmd") or ())
            if cid and "in/probe.txt" in self.container_files.get(cid, {}) and "out/hello.txt" in " ".join(cmd):
                self.container_files[cid]["out/hello.txt"] = self.container_files[cid]["in/probe.txt"]
            return _frame(1, self.exec_stdout) + _frame(2, self.exec_stderr)
        if method == "GET" and "/archive" in path:
            if self.copy_out_archive is not None:
                return self.copy_out_archive
            cid = path.split("/")[2]
            parsed = urlsplit(path)
            req_path = unquote(parse_qs(parsed.query).get("path", [""])[0])
            rel = req_path.split("/workspace/", 1)[-1].lstrip("/")
            data = self.container_files.get(cid, {}).get(rel)
            if data is None:
                raise DockerError(404)
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w") as tf:
                info = tarfile.TarInfo(Path(rel).name)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            return buf.getvalue()
        if method == "DELETE" and path.startswith("/images/"):
            ref = unquote(path.split("/images/", 1)[1].split("?")[0])
            if ref not in self.images:
                raise DockerError(404)
            self.images.pop(ref, None)
            self.image_files.pop(ref, None)
            return b""
        if method == "DELETE" and path.startswith("/containers/"):
            cid = path.split("/")[2].split("?")[0]
            if not self.keep_container_on_delete:
                self.containers.pop(cid, None)
                self.container_files.pop(cid, None)
            return b""
        raise AssertionError(f"Unexpected request call: {method} {path}")


def _make_spec(level: str = "runc", network: str = "no-network") -> SandboxSpec:
    return SandboxSpec(
        run_id="run-1",
        execution_id="exec-1",
        role="candidate",
        isolation_level=level,  # type: ignore[arg-type]
        network_mode=network,  # type: ignore[arg-type]
        cpu_quota_cores=2,
        memory_limit_bytes=512 * 1024 * 1024,
        pids_limit=256,
        env_whitelist={"OPENAI_BASE_URL": "http://gateway:8080/v1"},
    )


@pytest.mark.unit
def test_preflight_runc_vs_runsc_and_zero_fallback() -> None:
    runc_only = _MockDockerEngine(runtimes={"runc": {"path": "runc"}})
    backend = DockerSandboxBackend(engine=runc_only)
    asyncio.run(backend.preflight("runc"))
    caps = backend.capabilities()
    assert caps.backend_type == "docker_runc"
    assert caps.isolation_level == "runc"
    assert caps.supports_offline_nic_removal is False
    assert caps.supports_cgroup_v2_memory_current is True
    assert caps.supports_snapshot_resume is True
    assert isinstance(backend, SnapshotCapable)

    # Missing runsc MUST raise SandboxUnavailableError with ZERO fallback to runc
    with pytest.raises(SandboxUnavailableError, match="runsc"):
        asyncio.run(backend.preflight("runsc"))

    # Missing version info also blocks runsc
    no_version = _MockDockerEngine(runtimes={"runc": {}, "runsc": {"path": "/usr/bin/runsc"}}, version={})
    with pytest.raises(SandboxUnavailableError, match="runsc"):
        asyncio.run(DockerSandboxBackend(engine=no_version).preflight("runsc"))

    # With runsc + version present, runsc succeeds
    with_runsc = _MockDockerEngine(runtimes={"runc": {"path": "runc"}, "runsc": {"path": "/usr/bin/runsc"}})
    strong_backend = DockerSandboxBackend(engine=with_runsc)
    asyncio.run(strong_backend.preflight("runsc"))
    assert strong_backend.capabilities().backend_type == "docker_runsc"

    # verify_exec_probe failure raises SandboxUnavailableError
    failing_probe = DockerSandboxBackend(engine=with_runsc, verify_exec_probe=lambda _lvl: False)
    with pytest.raises(SandboxUnavailableError):
        asyncio.run(failing_probe.preflight("runc"))


@pytest.mark.unit
def test_create_container_security_config_runc_vs_runsc() -> None:
    engine = _MockDockerEngine(runtimes={"runc": {}, "runsc": {"path": "/usr/bin/runsc"}})
    backend = DockerSandboxBackend(engine=engine)

    h1 = asyncio.run(backend.create(_make_spec("runc", "no-network")))
    c1_cfg = engine.containers["cid-1"]["Config"]
    host1 = c1_cfg["HostConfig"]
    assert host1["CapDrop"] == ["ALL"]
    assert host1["SecurityOpt"] == ["no-new-privileges"]
    assert host1["Mounts"] == []
    assert host1["NetworkMode"] == "none"
    assert host1["NanoCpus"] == 2_000_000_000
    assert host1["Memory"] == 512 * 1024 * 1024
    assert host1["PidsLimit"] == 256
    assert "Runtime" not in host1
    assert "GOMAXPROCS=2" in c1_cfg["Env"]
    assert "MAKEFLAGS=-j2" in c1_cfg["Env"]
    assert "OPENAI_BASE_URL=http://gateway:8080/v1" in c1_cfg["Env"]
    assert c1_cfg["Labels"] == {"corsi.run": "run-1", "corsi.execution": "exec-1", "corsi.role": "candidate"}

    h2 = asyncio.run(backend.create(_make_spec("runsc", "egress-gateway")))
    host2 = engine.containers["cid-2"]["Config"]["HostConfig"]
    assert host2["Runtime"] == "runsc"
    assert host2["NetworkMode"] != "none"
    assert host2["Mounts"] == [{"Type": "volume", "Target": "/tmp/workspace"}]
    assert h1 != h2

    from corsi.substrate.sandbox.backends.docker_backend import _inject_egress_spec_env

    egress_env: dict[str, str] = {}
    _inject_egress_spec_env(
        egress_env,
        SandboxSpec(
            run_id="r",
            execution_id="e",
            role="target",
            isolation_level="runc",
            network_mode="egress-gateway",
            cpu_quota_cores=1,
            memory_limit_bytes=64 * 1024 * 1024,
            pids_limit=32,
            egress_endpoint="http://127.0.0.1:18080/",
            egress_token="lease-tok",
        ),
    )
    assert egress_env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:18080"
    assert egress_env["ANTHROPIC_API_KEY"] == "lease-tok"

    # trusted_mounts (SB-P4) and copy_in validation
    mounted_backend = DockerSandboxBackend(
        engine=engine,
        trusted_mounts=[{"Type": "bind", "Source": "/opt/readonly", "Target": "/opt/readonly", "ReadOnly": True}],
    )
    h3 = asyncio.run(mounted_backend.create(_make_spec("runc")))
    assert engine.containers["cid-3"]["Config"]["HostConfig"]["Mounts"] == [
        {"Type": "bind", "Source": "/opt/readonly", "Target": "/opt/readonly", "ReadOnly": True}
    ]

    ws_mounted_backend = DockerSandboxBackend(
        engine=engine,
        trusted_mounts=[{"Type": "bind", "Source": "/host/ws", "Target": "/tmp/workspace", "ReadOnly": False}],
    )
    asyncio.run(ws_mounted_backend.create(_make_spec("runsc")))
    assert engine.containers["cid-4"]["Config"]["HostConfig"]["Mounts"] == [
        {"Type": "bind", "Source": "/host/ws", "Target": "/tmp/workspace", "ReadOnly": False}
    ]
    asyncio.run(mounted_backend.copy_in(h3, b"tar-bytes", "/tmp/workspace"))
    assert engine.copied_in[-1][0] == "/containers/cid-3/archive?path=/tmp/workspace"
    assert "corsi-egress" in engine.networks
    assert ("POST", "/networks/create", {"Name": "corsi-egress", "Driver": "bridge", "CheckDuplicate": True}) in engine.calls
    with pytest.raises(ValueError, match="canonical absolute POSIX"):
        asyncio.run(mounted_backend.copy_in(h3, b"tar-bytes", "relative/path"))
    with pytest.raises(ValueError, match="canonical absolute POSIX"):
        asyncio.run(mounted_backend.copy_in(h3, b"tar-bytes", "/tmp/../etc"))


@pytest.mark.unit
def test_exec_timeout_memory_copy_out_and_destroy(tmp_path: Path) -> None:
    # Prepare tar with SUID file and symlink for copy_out sanitization check
    suid_tar_buf = io.BytesIO()
    with tarfile.open(fileobj=suid_tar_buf, mode="w") as archive:
        info = tarfile.TarInfo("result.txt")
        data = b"hello"
        info.size = len(data)
        info.mode = 0o4755
        archive.addfile(info, io.BytesIO(data))

    cgroup_dir = tmp_path / "cgroup"
    (cgroup_dir / "cid-1").mkdir(parents=True)
    (cgroup_dir / "cid-1" / "memory.current").write_text("1048576\n", encoding="utf-8")

    engine = _MockDockerEngine(
        exec_stdout=b"out-line\n",
        exec_stderr=b"err-line\n",
        copy_out_archive=suid_tar_buf.getvalue(),
    )
    event_log = ObservationStream(tmp_path / "events", "run-1")
    backend = DockerSandboxBackend(engine=engine, cgroup_base=cgroup_dir, event_log=event_log)
    hid = asyncio.run(backend.create(_make_spec("runc")))

    res = asyncio.run(backend.exec(hid, ["/bin/echo", "ok"], command_id="cmd-1", timeout_sec=2.0))
    assert res.exit_code == 0
    assert res.timed_out is False
    assert res.stdout == "out-line\n"
    assert res.stderr == "err-line\n"
    assert res.peak_memory_bytes == 1048576

    records, _ = event_log.read_after(limit=100)
    events = [r for r in records if r.get("command_id") == "cmd-1"]
    assert len(events) == 1
    assert events[0]["kind"] == "sandbox_exec"
    assert events[0]["run_id"] == "run-1"
    assert events[0]["execution_id"] == "exec-1"
    assert events[0]["payload"]["backend_type"] == "docker_runc"
    assert events[0]["payload"]["exit_code"] == 0
    assert events[0]["payload"]["timed_out"] is False

    clean_bytes, meta = asyncio.run(backend.copy_out(hid, ["result.txt"]))
    assert meta["files"][0]["mode"] == 0o755
    with tarfile.open(fileobj=io.BytesIO(clean_bytes), mode="r:*") as clean_tar:
        assert clean_tar.getmember("result.txt").mode == 0o755

    assert asyncio.run(backend.destroy(hid)) is True
    # Confirm GET /containers/{cid}/json was called after DELETE
    assert any(m == "GET" and p == "/containers/cid-1/json" for m, p, _ in engine.calls)

    # Timeout test -> exit_code 124 and logs sandbox_exec with timed_out=True
    slow_engine = _MockDockerEngine(exec_delay=0.5)
    slow_backend = DockerSandboxBackend(
        engine=slow_engine,
        memory_reader=lambda _cid: 2048,
        event_log=event_log,
    )
    slow_hid = asyncio.run(slow_backend.create(_make_spec("runsc")))
    timed = asyncio.run(slow_backend.exec(slow_hid, ["/bin/sleep", "5"], command_id="cmd-to", timeout_sec=0.05))
    assert timed.timed_out is True
    assert timed.exit_code == 124
    assert timed.peak_memory_bytes == 2048

    records, _ = event_log.read_after(limit=100)
    to_events = [r for r in records if r.get("command_id") == "cmd-to"]
    assert len(to_events) == 1
    assert to_events[0]["kind"] == "sandbox_exec"
    assert to_events[0]["payload"]["backend_type"] == "docker_runsc"
    assert to_events[0]["payload"]["exit_code"] == 124
    assert to_events[0]["payload"]["timed_out"] is True

    # Destroy returns False if container still present on inspect
    sticky_engine = _MockDockerEngine(keep_container_on_delete=True)
    sticky_backend = DockerSandboxBackend(engine=sticky_engine)
    sticky_hid = asyncio.run(sticky_backend.create(_make_spec("runc")))
    assert asyncio.run(sticky_backend.destroy(sticky_hid)) is False


@pytest.mark.unit
def test_shared_docker_helpers() -> None:
    runc_engine = _MockDockerEngine(runtimes={"runc": {"path": "runc"}})
    assert verify_docker_runtime(runc_engine, "runc") == {}
    with pytest.raises(SandboxUnavailableError, match="runsc"):
        verify_docker_runtime(runc_engine, "runsc")

    runsc_engine = _MockDockerEngine(runtimes={"runc": {}, "runsc": {"path": "/usr/bin/runsc"}})
    info = verify_docker_runtime(runsc_engine, "runsc")
    assert "runsc" in info["Runtimes"]

    cfg = build_hardened_host_config(
        network_mode="none",
        runtime="runsc",
        memory_bytes=128 * 1024 * 1024,
        pids_limit=64,
        nano_cpus=None,
        mounts=None,
        log_config={"Type": "json-file"},
    )
    assert cfg["CapDrop"] == ["ALL"]
    assert cfg["SecurityOpt"] == ["no-new-privileges"]
    assert cfg["Runtime"] == "runsc"
    assert "NanoCpus" not in cfg
    assert "Mounts" not in cfg
    assert cfg["LogConfig"] == {"Type": "json-file"}

    assert confirm_container_absent(runc_engine, "missing-cid") is True
    runc_engine.containers["present-cid"] = {"Id": "present-cid"}
    assert confirm_container_absent(runc_engine, "present-cid") is False


@pytest.mark.unit
def test_kill_container_and_confirm_treats_missing_container_as_gone() -> None:
    engine = _MockDockerEngine()
    # Both the kill POST and the confirmation GET report 404 for a missing container.
    assert kill_container_and_confirm(engine, "absent-cid") is True
    assert ("POST", "/containers/absent-cid/kill", None) in engine.calls


@pytest.mark.unit
def test_kill_container_and_confirm_tolerates_kill_404() -> None:
    class _KillGoneEngine:
        def json(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
            if method == "POST" and path.endswith("/kill"):
                raise DockerError(404)
            if method == "GET" and path.endswith("/json"):
                return {"State": {"Running": False}}
            raise AssertionError(f"Unexpected json call: {method} {path}")

    assert kill_container_and_confirm(_KillGoneEngine(), "cid") is True  # type: ignore[arg-type]


@pytest.mark.unit
def test_kill_container_and_confirm_propagates_kill_errors_other_than_404() -> None:
    class _KillBrokenEngine:
        def json(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
            if method == "POST" and path.endswith("/kill"):
                raise DockerError(500)
            raise AssertionError(f"Unexpected json call: {method} {path}")

    with pytest.raises(DockerError) as exc_info:
        kill_container_and_confirm(_KillBrokenEngine(), "cid")  # type: ignore[arg-type]
    assert exc_info.value.status == 500


@pytest.mark.unit
def test_kill_container_and_confirm_propagates_unexpected_get_errors() -> None:
    class _BrokenEngine:
        def json(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
            if method == "POST" and path.endswith("/kill"):
                return {}
            raise DockerError(500)

    with pytest.raises(DockerError) as exc_info:
        kill_container_and_confirm(_BrokenEngine(), "cid")  # type: ignore[arg-type]
    assert exc_info.value.status == 500


@pytest.mark.unit
def test_relative_copy_out_normalization_and_kill_anchor() -> None:
    def _tar_bytes(entries: dict[str, bytes]) -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as archive:
            for name, content in entries.items():
                info = tarfile.TarInfo(name)
                info.size = len(content)
                info.mode = 0o644
                archive.addfile(info, io.BytesIO(content))
        return buf.getvalue()

    class _CopyOutEngine(_MockDockerEngine):
        def request(
            self,
            method: str,
            path: str,
            body: bytes | dict[str, Any] | None = None,
            *,
            archive: bool = False,
            timeout: float | None = None,
        ) -> bytes:
            if method == "GET" and "/archive?path=/workspace/logs/verifier/reward.txt" in path:
                self.calls.append((method, path, body))
                return _tar_bytes({"reward.txt": b"1.0\n"})
            if method == "GET" and "/archive?path=/logs/verifier/reward.txt" in path:
                self.calls.append((method, path, body))
                return _tar_bytes({"reward.txt": b"1.0\n"})
            if method == "GET" and "/archive?path=/workspace/." in path:
                self.calls.append((method, path, body))
                return _tar_bytes({"workspace/answer.txt": b"hello\n", "workspace/logs/out.txt": b"ok"})
            return super().request(method, path, body, archive=archive, timeout=timeout)

    engine = _CopyOutEngine()
    backend = DockerSandboxBackend(engine=engine)
    spec = SandboxSpec(
        run_id="r-copy",
        execution_id="e-copy",
        role="verifier",
        isolation_level="runc",
        network_mode="no-network",
        cpu_quota_cores=1,
        memory_limit_bytes=512 * 1024 * 1024,
        pids_limit=64,
        working_dir="/workspace",
    )
    hid = asyncio.run(backend.create(spec))

    reward_tar, _ = asyncio.run(backend.copy_out(hid, ["logs/verifier/reward.txt"]))
    with tarfile.open(fileobj=io.BytesIO(reward_tar), mode="r:*") as tf:
        assert [m.name for m in tf] == ["logs/verifier/reward.txt"]
        assert tf.extractfile("logs/verifier/reward.txt").read() == b"1.0\n"

    abs_reward_tar, _ = asyncio.run(backend.copy_out(hid, ["/logs/verifier/reward.txt"]))
    with tarfile.open(fileobj=io.BytesIO(abs_reward_tar), mode="r:*") as tf:
        assert [m.name for m in tf] == ["logs/verifier/reward.txt"]
        assert tf.extractfile("logs/verifier/reward.txt").read() == b"1.0\n"

    with pytest.raises(ValueError, match="Invalid copy_out path"):
        asyncio.run(backend.copy_out(hid, ["/logs/../etc/passwd"]))

    dot_tar, _ = asyncio.run(backend.copy_out(hid, ["."]))
    with tarfile.open(fileobj=io.BytesIO(dot_tar), mode="r:*") as tf:
        assert sorted(m.name for m in tf) == ["answer.txt", "logs/out.txt"]

    asyncio.run(backend.exec(hid, ["/bin/echo", "ok"], command_id="cmd-timeout", timeout_sec=12.0))
    assert engine.request_timeouts[-1] == 14.0

    snap_ref = asyncio.run(backend.snapshot(hid))
    assert snap_ref.startswith("corsi-snap:snap-")
    assert snap_ref in engine.images
    with pytest.raises(ValueError, match="no-network"):
        asyncio.run(backend.create_offline_from_snapshot(snap_ref, _make_spec(network="egress-gateway")))
    with pytest.raises(ValueError, match="egress"):
        asyncio.run(
            backend.create_offline_from_snapshot(
                snap_ref,
                SandboxSpec(
                    run_id="r-copy",
                    execution_id="e-snap-bad-ep",
                    role="verifier",
                    isolation_level="runc",
                    network_mode="no-network",
                    egress_endpoint="http://127.0.0.1:9999",
                    cpu_quota_cores=1,
                    memory_limit_bytes=256 * 1024 * 1024,
                    pids_limit=64,
                ),
            )
        )
    snap_hid = asyncio.run(
        backend.create_offline_from_snapshot(
            snap_ref,
            SandboxSpec(
                run_id="r-copy",
                execution_id="e-snap-b",
                role="verifier",
                isolation_level="runc",
                network_mode="no-network",
                cpu_quota_cores=1,
                memory_limit_bytes=256 * 1024 * 1024,
                pids_limit=64,
            ),
        )
    )
    snap_cid = [c["Id"] for c in engine.containers.values() if c["Config"]["Image"] == snap_ref][0]
    assert engine.containers[snap_cid]["Config"]["HostConfig"]["NetworkMode"] == "none"
    assert asyncio.run(backend.destroy(snap_hid)) is True
    assert asyncio.run(backend.delete_snapshot(snap_ref)) is True
    assert asyncio.run(backend.delete_snapshot(snap_ref)) is False


def test_docker_backend_probe_capacity_and_contract_suite() -> None:
    engine = _MockDockerEngine(running_containers=[{"Id": "c1"}, {"Id": "c2"}])
    backend = DockerSandboxBackend(engine=engine, default_level="runc")
    assert isinstance(backend, CapacityProbeCapable)
    cap = asyncio.run(backend.probe_capacity())
    assert cap.backend_type == "docker_runc"
    assert cap.available_cpu_cores == 8.0
    assert cap.available_memory_bytes == 16 * 1024 * 1024 * 1024
    assert cap.active_executions == 2
    assert cap.node_id == "worker-01"
    assert cap.healthy is True

    run_backend_contract_suite(backend, image="python:3.11.5-slim")

    failing = DockerSandboxBackend(engine=_MockDockerEngine(fail_on_info=True))
    with pytest.raises(SandboxUnavailableError, match="capacity probe failed"):
        asyncio.run(failing.probe_capacity())


@pytest.mark.unit
def test_docker_backend_create_clears_image_entrypoint() -> None:
    engine = _MockDockerEngine()
    backend = DockerSandboxBackend(engine=engine, image="corsi-runtime-framework:verify", default_level="runc")
    hid = asyncio.run(backend.create(_make_spec()))
    try:
        created_cfg = [body for method, path, body in engine.calls if method == "POST" and "/containers/create" in path]
        assert len(created_cfg) == 1
        assert created_cfg[0]["Entrypoint"] == []
        assert created_cfg[0]["Cmd"] == ["sleep", "infinity"]
    finally:
        asyncio.run(backend.destroy(hid))


@pytest.mark.unit
def test_docker_backend_tool_mount_validation_and_readonly_bind_mount(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(ValueError, match="absolute directory"):
        DockerSandboxBackend(engine=_MockDockerEngine(), tool_mount="relative/path")
    with pytest.raises(ValueError, match="existing directory"):
        DockerSandboxBackend(engine=_MockDockerEngine(), tool_mount=tmp_path / "missing")
    file_path = tmp_path / "tool.bin"
    file_path.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="existing directory"):
        DockerSandboxBackend(engine=_MockDockerEngine(), tool_mount=file_path)

    tools_dir = tmp_path / "tools"
    tools_dir.mkdir()
    with pytest.raises(ValueError, match="Duplicate mount"):
        DockerSandboxBackend(
            engine=_MockDockerEngine(),
            tool_mount=tools_dir,
            trusted_mounts=[{"Type": "bind", "Source": str(tools_dir), "Target": "/opt/corsi-harness"}],
        )

    engine = _MockDockerEngine()
    backend = DockerSandboxBackend(engine=engine, default_level="runc", tool_mount=tools_dir)
    hid = asyncio.run(backend.create(_make_spec()))
    try:
        created_cfg = [body for method, path, body in engine.calls if method == "POST" and "/containers/create" in path]
        assert len(created_cfg) == 1
        mounts = created_cfg[0]["HostConfig"]["Mounts"]
        assert {
            "Type": "bind",
            "Source": str(tools_dir.resolve()),
            "Target": "/opt/corsi-harness",
            "ReadOnly": True,
        } in mounts

        asyncio.run(backend.exec(hid, ["my-agent", "--acp"], command_id="cmd-tm", timeout_sec=5.0))
        exec_cfg = list(engine.execs.values())[-1]["Cfg"]
        assert exec_cfg["Cmd"][:2] == ["/bin/sh", "-c"]
        assert "/opt/corsi-harness/bin:/opt/corsi-harness${PATH:+:$PATH}" in exec_cfg["Cmd"][2]
        assert exec_cfg["Cmd"][3:] == ["--", "my-agent", "--acp"]

        captured_spawn: dict[str, Any] = {}

        class _FakeStream:
            async def close(self) -> None:
                return None

        async def _fake_spawn(spec: Any, **_kwargs: Any) -> _FakeStream:
            captured_spawn["command"] = spec.command
            return _FakeStream()

        import corsi.substrate.sandbox.backends.docker_backend as docker_backend_mod

        monkeypatch.setattr(docker_backend_mod.SubprocessStdioStream, "spawn", _fake_spawn)
        stream = asyncio.run(backend.open_stdio(hid, ["my-agent", "--acp"]))
        asyncio.run(stream.close())
        shell_cmd = captured_spawn["command"][-1]
        assert "export PATH='/opt/corsi-harness/bin:/opt/corsi-harness'\"${PATH:+:$PATH}\"" in shell_cmd
    finally:
        asyncio.run(backend.destroy(hid))


@pytest.mark.unit
def test_full_workspace_export_preserves_empty_dirs_git_and_permissions():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as archive:
        for path in ("workspace", "workspace/output", "workspace/.git"):
            directory = tarfile.TarInfo(path)
            directory.type = tarfile.DIRTYPE
            archive.addfile(directory)
        head = tarfile.TarInfo("workspace/.git/HEAD")
        head.size, head.mode = 4, 0o4755
        archive.addfile(head, io.BytesIO(b"main"))
    engine = _MockDockerEngine(copy_out_archive=buf.getvalue())
    backend = DockerSandboxBackend(engine=engine)
    handle = asyncio.run(backend.create(replace(_make_spec(), working_dir="/workspace")))
    payload, metadata = asyncio.run(backend.copy_out(handle, ["/workspace"], allow_nested_git=True))
    assert metadata["files"][0]["path"] == "workspace/.git/HEAD"
    with tarfile.open(fileobj=io.BytesIO(payload)) as archive:
        assert archive.getmember("workspace/output").isdir()
        assert archive.getmember("workspace/.git/HEAD").mode == 0o755
    asyncio.run(backend.copy_in(handle, payload, "/"))
    assert next(iter(engine.container_files.values()))["workspace/.git/HEAD"] == b"main"
    with pytest.raises(ValueError, match="nested_git_forbidden"):
        asyncio.run(backend.copy_out(handle, ["/workspace"]))
    engine.copy_out_archive = bytes(10240)
    with pytest.raises(CopyOutRejected, match="root directory"):
        asyncio.run(backend.copy_out(handle, ["/workspace"], allow_nested_git=True))
    with pytest.raises(ValueError, match="requires /workspace"):
        asyncio.run(backend.copy_out(handle, ["/workspace", "/etc"], allow_nested_git=True))
    assert asyncio.run(backend.destroy(handle))


@pytest.mark.unit
def test_snapshot_restore_and_delete_reject_unmanaged_images():
    backend = DockerSandboxBackend(engine=_MockDockerEngine())
    with pytest.raises(ValueError, match="snapshot reference"):
        asyncio.run(backend.create_offline_from_snapshot("ubuntu:latest", _make_spec()))
    with pytest.raises(ValueError, match="snapshot reference"):
        asyncio.run(backend.delete_snapshot("ubuntu:latest"))


@pytest.mark.unit
@pytest.mark.parametrize("kind", ["link", "oversized"])
def test_snapshot_rejects_candidate_entries(kind):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as archive:
        root = tarfile.TarInfo("workspace")
        root.type = tarfile.DIRTYPE
        archive.addfile(root)
        entry = tarfile.TarInfo("workspace/result")
        if kind == "link":
            entry.type = tarfile.SYMTYPE
            entry.linkname = "/etc"
        else:
            entry.size = 16 * 1024 * 1024 + 1
        archive.addfile(entry, io.BytesIO(bytes(entry.size)) if entry.size else None)
    backend = DockerSandboxBackend(engine=_MockDockerEngine(copy_out_archive=buf.getvalue()))
    handle = asyncio.run(backend.create(replace(_make_spec(), working_dir="/workspace")))
    with pytest.raises(CopyOutRejected, match="link_forbidden|byte limit"):
        asyncio.run(backend.copy_out(handle, ["/workspace"], allow_nested_git=True))
    assert asyncio.run(backend.destroy(handle))


@pytest.mark.unit
@pytest.mark.parametrize(
    ("failure", "expected"),
    [(DockerResponseTooLarge(), CopyOutRejected), (DockerError(500), DockerError), (ValueError(), ValueError)],
)
def test_snapshot_distinguishes_transport_errors(failure, expected):
    class Engine(_MockDockerEngine):
        def request(self, method, path, *args, **kwargs):
            if method == "GET" and "/archive?" in path:
                raise failure
            return super().request(method, path, *args, **kwargs)

    backend = DockerSandboxBackend(engine=Engine())
    handle = asyncio.run(backend.create(replace(_make_spec(), working_dir="/workspace")))
    with pytest.raises(expected) as error:
        asyncio.run(backend.copy_out(handle, ["/workspace"], allow_nested_git=True))
    assert type(error.value) is expected
    assert asyncio.run(backend.destroy(handle))


@pytest.mark.unit
@pytest.mark.parametrize(
    ("method", "path", "archive", "explicit_timeout", "expected_timeout"),
    [
        ("GET", "/info", False, None, 10),
        ("GET", "/version", False, None, 10),
        ("GET", "/containers/cid-1/json", False, None, 10),
        ("GET", "/exec/eid-1/json", False, None, 10),
        ("POST", "/containers/cid-1/exec", False, None, 10),
        ("POST", "/containers/cid-1/kill", False, None, 10),
        ("POST", "/networks/create", False, None, 30),
        ("POST", "/containers/create?name=demo", False, None, 30),
        ("POST", "/containers/cid-1/start", False, None, 30),
        ("DELETE", "/containers/cid-1?force=1&v=1", False, None, 30),
        ("DELETE", "/images/corsi-snap%3As1?force=1", False, None, 30),
        ("DELETE", "/networks/net-1", False, None, 30),
        ("GET", "/containers/cid-1/archive?path=%2Fworkspace", False, None, 60),
        ("PUT", "/containers/cid-1/archive?path=%2Fworkspace", True, None, 60),
        ("POST", "/commit?container=cid-1&repo=corsi-snap&tag=s1", False, None, 120),
        ("POST", "/exec/eid-1/start", False, 17, 17),
        ("GET", "/info", False, 3, 3),
    ],
)
def test_docker_api_four_tier_default_timeouts(
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    archive: bool,
    explicit_timeout: float | None,
    expected_timeout: float,
) -> None:
    import corsi.substrate.sandbox.docker_api as docker_api_mod

    seen: list[float | None] = []

    class _FakeResponse:
        status = 200

        def read(self, _limit: int) -> bytes:
            return b"{}"

    class _FakeConnection:
        def __init__(self, _host: str, *, timeout: float | None = None) -> None:
            seen.append(timeout)

        def request(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        def getresponse(self) -> _FakeResponse:
            return _FakeResponse()

        def close(self) -> None:
            return None

    monkeypatch.setattr(docker_api_mod, "_Connection", _FakeConnection)
    api = docker_api_mod.DockerAPI()
    body = b"tar" if archive else ({"k": "v"} if method == "POST" else None)
    api.request(method, path, body, archive=archive, timeout=explicit_timeout)
    assert seen[-1] == expected_timeout

    if not archive:
        api.json(method, path, body, timeout=explicit_timeout)
        assert seen[-1] == expected_timeout
