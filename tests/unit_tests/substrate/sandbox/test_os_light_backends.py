# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for BwrapLinuxBackend and SeatbeltDarwinBackend (including real Darwin sandbox-exec)."""

from __future__ import annotations

import asyncio
import io
import os
import sys
import tarfile
import time
from pathlib import Path

import pytest

from corsi.substrate.sandbox import terminal_session
from corsi.substrate.sandbox.backends.bwrap_linux import (
    BwrapLinuxBackend,
    build_bwrap_argv,
    build_seccomp_spec,
    compile_seccomp_bpf,
    render_nftables_rules,
)
from corsi.substrate.sandbox.backends.protocol import SandboxSpec, SandboxUnavailableError
from corsi.substrate.sandbox.backends.seatbelt_darwin import (
    SeatbeltDarwinBackend,
    build_sbpl_profile,
)
from corsi.substrate.sandbox.terminal_session import TerminalSession
from corsi.substrate.telemetry.observation_stream import ObservationStream


def _os_light_spec(
    *,
    network_mode: str = "no-network",
    denied_paths: tuple[str, ...] = (),
    proxy_port: int | None = None,
) -> SandboxSpec:
    return SandboxSpec(
        run_id="run-os",
        execution_id="exec-os",
        role="candidate",
        isolation_level="os_light",
        network_mode=network_mode,  # type: ignore[arg-type]
        cpu_quota_cores=2,
        memory_limit_bytes=256 * 1024 * 1024,
        pids_limit=128,
        denied_paths=denied_paths,
        proxy_port=proxy_port,
    )


@pytest.mark.unit
def test_bwrap_builders_seccomp_and_nftables(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    secret_dir = ws / "secrets"
    secret_dir.mkdir(parents=True)
    secret_file = secret_dir / "key.pem"
    secret_file.write_text("secret", encoding="utf-8")

    spec = _os_light_spec(network_mode="no-network", denied_paths=(str(secret_file),))
    cmd = build_bwrap_argv(spec, str(ws), ["/bin/echo", "hi"], seccomp_fd=9)

    assert cmd[0] == "/usr/bin/bwrap"
    assert cmd[1:4] == ["--ro-bind", "/", "/"]
    assert cmd[4:6] == ["--dev", "/dev"]
    assert "--bind" in cmd
    assert "--unshare-user" in cmd
    assert "--unshare-pid" in cmd
    assert "--unshare-net" in cmd
    assert "--die-with-parent" in cmd
    assert "--new-session" in cmd
    assert "--chdir" in cmd
    assert "--seccomp" in cmd
    assert "9" in cmd
    # Ancestor pinning + /dev/null mask
    assert str(secret_dir) in cmd
    assert "/dev/null" in cmd
    assert str(secret_file) in cmd
    assert cmd[-3:] == ["--", "/bin/echo", "hi"]

    rel_spec = _os_light_spec(network_mode="no-network", denied_paths=(".git/hooks/pre-commit",))
    rel_cmd = build_bwrap_argv(rel_spec, str(ws), ["/bin/true"])
    assert str(ws / ".git" / "hooks" / "pre-commit") in rel_cmd

    egress_spec = _os_light_spec(network_mode="egress-gateway", proxy_port=8080)
    egress_cmd = build_bwrap_argv(egress_spec, str(ws), ["/bin/true"])
    assert "--unshare-net" not in egress_cmd

    seccomp = build_seccomp_spec()
    assert seccomp["prctl"]["PR_SET_NO_NEW_PRIVS"] == 1
    assert seccomp["prctl"]["PR_SET_DUMPABLE"] == 0
    blocked = set(seccomp["blocked_syscalls"])
    assert {
        "socket(AF_UNIX)",
        "io_uring_setup",
        "io_uring_enter",
        "io_uring_register",
        "ptrace",
        "mount",
        "umount2",
    } <= blocked

    nft = render_nftables_rules(8080)
    assert "policy drop;" in nft
    assert "udp dport 53 drop" in nft
    assert "tcp dport 53 drop" in nft
    assert "169.254.0.0/16 drop" in nft
    assert "100.100.100.100 drop" in nft
    assert "10.0.0.0/8" in nft
    assert "172.16.0.0/12" in nft
    assert "192.168.0.0/16" in nft
    assert "fd00:ec2::254 drop" in nft
    assert "127.0.0.1 tcp dport 8080 accept" in nft


@pytest.mark.unit
def test_bwrap_preflight_failures_and_mock_lifecycle(tmp_path: Path) -> None:
    fake_bwrap = tmp_path / "bwrap"
    fake_bwrap.write_text("#!/bin/sh\n", encoding="utf-8")

    # Non-linux rejected
    win_backend = BwrapLinuxBackend(bwrap_bin=str(fake_bwrap), platform="darwin")
    with pytest.raises(SandboxUnavailableError, match="Linux"):
        asyncio.run(win_backend.preflight("os_light"))

    # AppArmor userns restriction rejected
    apparmor_file = tmp_path / "apparmor_userns"
    apparmor_file.write_text("1\n", encoding="utf-8")
    blocked_backend = BwrapLinuxBackend(
        bwrap_bin=str(fake_bwrap),
        platform="linux",
        apparmor_userns_path=apparmor_file,
    )
    with pytest.raises(SandboxUnavailableError, match="AppArmor"):
        asyncio.run(blocked_backend.preflight("os_light"))

    # Probe failure rejected
    apparmor_file.write_text("0\n", encoding="utf-8")
    probe_fail_backend = BwrapLinuxBackend(
        bwrap_bin=str(fake_bwrap),
        platform="linux",
        apparmor_userns_path=apparmor_file,
        verify_exec_probe=lambda: False,
    )
    with pytest.raises(SandboxUnavailableError):
        asyncio.run(probe_fail_backend.preflight("os_light"))

    # Passing preflight + create/copy_in/exec/copy_out/destroy with mock runner
    cgroup_dir = tmp_path / "cgroup"
    cgroup_dir.mkdir()
    (cgroup_dir / "memory.current").write_text("4096\n", encoding="utf-8")

    recorded_envs: list[dict[str, str]] = []

    def _mock_runner(cmd: list[str], *, cwd: str, env: dict[str, str], timeout_sec: float) -> dict[str, object]:
        del cmd, cwd, timeout_sec
        recorded_envs.append(env)
        return {"exit_code": 0, "stdout": "ok\n", "stderr": "", "timed_out": False}

    ok_backend = BwrapLinuxBackend(
        bwrap_bin=str(fake_bwrap),
        platform="linux",
        apparmor_userns_path=apparmor_file,
        verify_exec_probe=lambda: True,
        runner=_mock_runner,
        cgroup_base=cgroup_dir,
        workspace_root=tmp_path / "workspaces",
    )
    asyncio.run(ok_backend.preflight("os_light"))
    caps = ok_backend.capabilities()
    assert caps.backend_type == "bwrap_linux"
    assert caps.supports_cgroup_v2_memory_current is True

    hid = asyncio.run(ok_backend.create(_os_light_spec()))
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w") as archive:
        info = tarfile.TarInfo("out.txt")
        info.size = 5
        info.mode = 0o644
        archive.addfile(info, io.BytesIO(b"hello"))
    asyncio.run(ok_backend.copy_in(hid, tar_buf.getvalue(), "."))
    res = asyncio.run(ok_backend.exec(hid, ["/bin/echo", "ok"], command_id="c1", timeout_sec=2.0))
    assert res.exit_code == 0
    assert res.peak_memory_bytes == 4096
    assert recorded_envs[0]["GOMAXPROCS"] == "2"

    _, meta = asyncio.run(ok_backend.copy_out(hid, ["out.txt"]))
    assert meta["files"][0]["path"] == "out.txt"
    assert asyncio.run(ok_backend.destroy(hid)) is True


@pytest.mark.unit
def test_seatbelt_sbpl_realpath_and_network_rules(tmp_path: Path) -> None:
    target_dir = tmp_path / "real_ws"
    target_dir.mkdir()
    symlink_ws = tmp_path / "link_ws"
    symlink_ws.symlink_to(target_dir)
    denied = target_dir / "secret.txt"
    denied.write_text("top-secret", encoding="utf-8")

    sbpl_no_net = build_sbpl_profile(symlink_ws, network_mode="no-network", denied_paths=[str(denied)])
    assert "(version 1)" in sbpl_no_net
    assert "(deny default)" in sbpl_no_net
    assert f'(subpath "{os.path.realpath(symlink_ws)}")' in sbpl_no_net
    assert f'(deny file-write* (subpath "{os.path.realpath(denied)}"))' in sbpl_no_net
    assert "(deny network*)" in sbpl_no_net

    sbpl_rel = build_sbpl_profile(symlink_ws, network_mode="no-network", denied_paths=[".git/hooks/pre-commit"])
    expected_hook = os.path.realpath(target_dir / ".git" / "hooks" / "pre-commit")
    assert f'(deny file-write* (subpath "{expected_hook}"))' in sbpl_rel

    sbpl_egress = build_sbpl_profile(target_dir, network_mode="egress-gateway", proxy_port=9090)
    assert '(allow network-outbound (remote ip "localhost:9090"))' in sbpl_egress
    assert '(allow network-outbound (remote ip "127.0.0.1:9090"))' in sbpl_egress


@pytest.mark.unit
def test_terminal_session_requires_tmux_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(terminal_session.shutil, "which", lambda _name: None)
    with pytest.raises(RuntimeError, match="tmux executable is required"):
        TerminalSession(tmp_path / "sess")


def _pid_is_live(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.is_file():
        try:
            raw = stat_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        after_comm = raw.rsplit(")", 1)[-1].lstrip()
        if after_comm.startswith("Z"):
            return False
    return True


@pytest.mark.unit
def test_seatbelt_and_bwrap_subprocess_pgid_timeout_and_copy(tmp_path: Path) -> None:
    # Stub sandbox-exec: skips "-f <profile>" and execs target argv
    stub_sb = tmp_path / "stub_sandbox_exec.sh"
    stub_sb.write_text("#!/bin/sh\nshift 2\nexec \"$@\"\n", encoding="utf-8")
    stub_sb.chmod(0o755)

    sb_backend = SeatbeltDarwinBackend(sandbox_exec_bin=str(stub_sb), workspace_root=tmp_path / "sb_ws")
    sb_hid = asyncio.run(sb_backend.create(_os_light_spec()))
    try:
        tar_buf = io.BytesIO()
        with tarfile.open(fileobj=tar_buf, mode="w") as archive:
            info = tarfile.TarInfo("hello.txt")
            info.size = 5
            info.mode = 0o4755
            archive.addfile(info, io.BytesIO(b"world"))
        asyncio.run(sb_backend.copy_in(sb_hid, tar_buf.getvalue(), "."))

        res = asyncio.run(
            sb_backend.exec(
                sb_hid,
                [sys.executable, "-c", "import os; print(os.environ['GOMAXPROCS'])"],
                command_id="sb-env",
                timeout_sec=5.0,
            )
        )
        assert res.exit_code == 0
        assert res.stdout.strip() == "2"

        clean_bytes, meta = asyncio.run(sb_backend.copy_out(sb_hid, ["hello.txt"]))
        assert meta["files"][0]["mode"] == 0o755
        with tarfile.open(fileobj=io.BytesIO(clean_bytes), mode="r:*") as clean_tar:
            assert clean_tar.getmember("hello.txt").mode == 0o755

        pid_file = tmp_path / "sb_grandchild.pid"
        grandchild_script = (
            "import subprocess, sys, time; "
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
            f"open({str(pid_file)!r}, 'w').write(str(p.pid)); "
            "time.sleep(30)"
        )
        to_res = asyncio.run(
            sb_backend.exec(
                sb_hid,
                [sys.executable, "-c", grandchild_script],
                command_id="sb-pgid",
                timeout_sec=0.4,
            )
        )
        assert to_res.timed_out is True
        assert to_res.exit_code == 124
        if pid_file.exists():
            grandchild_pid = int(pid_file.read_text(encoding="utf-8"))
            for _ in range(40):
                if not _pid_is_live(grandchild_pid):
                    break
                time.sleep(0.025)
            assert not _pid_is_live(grandchild_pid)
    finally:
        assert asyncio.run(sb_backend.destroy(sb_hid)) is True

    # Stub bwrap: skips flags up to "--" and execs target argv
    stub_bwrap = tmp_path / "stub_bwrap.sh"
    stub_bwrap.write_text(
        '#!/bin/sh\nwhile [ "$#" -gt 0 ]; do if [ "$1" = "--" ]; then shift; break; fi; shift; done\nexec "$@"\n',
        encoding="utf-8",
    )
    stub_bwrap.chmod(0o755)

    bw_backend = BwrapLinuxBackend(bwrap_bin=str(stub_bwrap), platform="linux", workspace_root=tmp_path / "bw_ws")
    bw_hid = asyncio.run(bw_backend.create(_os_light_spec()))
    try:
        bw_to = asyncio.run(
            bw_backend.exec(
                bw_hid,
                [sys.executable, "-c", "import time; time.sleep(30)"],
                command_id="bw-pgid",
                timeout_sec=0.15,
            )
        )
        assert bw_to.timed_out is True
        assert bw_to.exit_code == 124
    finally:
        assert asyncio.run(bw_backend.destroy(bw_hid)) is True


@pytest.mark.unit
def test_os_light_backends_inject_egress_proxy_env_and_log_events(tmp_path: Path) -> None:
    stub_sb = tmp_path / "stub_sb.sh"
    stub_sb.write_text("#!/bin/sh\nshift 2\nexec \"$@\"\n", encoding="utf-8")
    stub_sb.chmod(0o755)

    stub_bw = tmp_path / "stub_bw.sh"
    stub_bw.write_text(
        '#!/bin/sh\nwhile [ "$#" -gt 0 ]; do if [ "$1" = "--" ]; then shift; break; fi; shift; done\nexec "$@"\n',
        encoding="utf-8",
    )
    stub_bw.chmod(0o755)

    env_script = (
        "import json, os; "
        "print(json.dumps({k: os.environ.get(k) for k in "
        "('HTTP_PROXY', 'HTTPS_PROXY', 'CORSI_EGRESS_PROXY', 'CORSI_COMMAND_ID', 'ANTHROPIC_BASE_URL')}))"
    )
    egress_spec = _os_light_spec(network_mode="egress-gateway", proxy_port=18181)

    event_log = ObservationStream(tmp_path / "events", "run-os")
    sb = SeatbeltDarwinBackend(
        sandbox_exec_bin=str(stub_sb),
        workspace_root=tmp_path / "sb_egress",
        event_log=event_log,
    )
    sb_hid = asyncio.run(sb.create(egress_spec))
    try:
        sb_res = asyncio.run(
            sb.exec(sb_hid, [sys.executable, "-c", env_script], command_id="cmd-sb-egress", timeout_sec=5.0)
        )
        assert sb_res.exit_code == 0
        assert '"http://127.0.0.1:18181"' in sb_res.stdout
        assert '"ANTHROPIC_BASE_URL": "http://127.0.0.1:18181"' in sb_res.stdout
        assert '"CORSI_COMMAND_ID": "cmd-sb-egress"' in sb_res.stdout
    finally:
        assert asyncio.run(sb.destroy(sb_hid)) is True

    bw = BwrapLinuxBackend(
        bwrap_bin=str(stub_bw),
        platform="linux",
        workspace_root=tmp_path / "bw_egress",
        event_log=event_log,
    )
    assert bw.capabilities().supports_enforced_egress_gateway is False
    with pytest.raises(SandboxUnavailableError, match="cannot kernel-enforce"):
        asyncio.run(bw.create(egress_spec))

    bw_hid = asyncio.run(bw.create(_os_light_spec(network_mode="no-network")))
    try:
        bw_res = asyncio.run(
            bw.exec(bw_hid, [sys.executable, "-c", env_script], command_id="cmd-bw-no-net", timeout_sec=5.0)
        )
        assert bw_res.exit_code == 0
        assert '"HTTP_PROXY": null' in bw_res.stdout
        assert '"CORSI_EGRESS_PROXY": null' in bw_res.stdout
    finally:
        assert asyncio.run(bw.destroy(bw_hid)) is True

    records, _ = event_log.read_after(limit=100)
    sb_events = [r for r in records if r.get("command_id") == "cmd-sb-egress"]
    assert len(sb_events) == 1
    assert sb_events[0]["kind"] == "sandbox_exec"
    assert sb_events[0]["payload"]["backend_type"] == "seatbelt_darwin"

    bw_events = [r for r in records if r.get("command_id") == "cmd-bw-no-net"]
    assert len(bw_events) == 1
    assert bw_events[0]["kind"] == "sandbox_exec"
    assert bw_events[0]["payload"]["backend_type"] == "bwrap_linux"


@pytest.mark.unit
def test_compile_seccomp_bpf_architectures_and_bwrap_pipe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import struct

    from corsi.substrate.sandbox.backends import bwrap_linux as bwrap_mod

    x86_bpf = compile_seccomp_bpf("x86_64")
    arm_bpf = compile_seccomp_bpf("aarch64")
    assert len(x86_bpf) == 14 * 8 and len(x86_bpf) % 8 == 0
    assert len(arm_bpf) == 14 * 8 and len(arm_bpf) % 8 == 0
    assert x86_bpf != arm_bpf

    with pytest.raises(SandboxUnavailableError, match="Unsupported architecture"):
        compile_seccomp_bpf("riscv64")

    # Dynamic jump offset check: shorter syscall table still jumps to ALLOW/EPERM accurately.
    monkeypatch.setitem(bwrap_mod._ARCH_SYSCALL_TABLE, "test_arch", (0xC000003E, (10, 20), 41))
    custom_bpf = compile_seccomp_bpf("test_arch")
    insns = [struct.unpack("<HBBI", custom_bpf[i : i + 8]) for i in range(0, len(custom_bpf), 8)]
    assert len(insns) == 10
    allow_idx, eperm_idx = len(insns) - 2, len(insns) - 1
    assert 2 + insns[1][2] == eperm_idx  # arch mismatch -> EPERM
    assert 4 + insns[3][1] == eperm_idx  # first blocked syscall -> EPERM
    assert 5 + insns[4][1] == eperm_idx  # second blocked syscall -> EPERM
    assert 6 + insns[5][2] == allow_idx  # non-socket -> ALLOW
    assert 8 + insns[7][1] == eperm_idx  # AF_UNIX -> EPERM

    stub_bw = tmp_path / "stub_bw_seccomp.sh"
    stub_bw.write_text('#!/bin/sh\necho "$@"\n', encoding="utf-8")
    stub_bw.chmod(0o755)
    monkeypatch.setattr("corsi.substrate.sandbox.backends.bwrap_linux.sys.platform", "linux")
    monkeypatch.setattr("corsi.substrate.sandbox.backends.bwrap_linux._platform.machine", lambda: "x86_64")

    backend = BwrapLinuxBackend(bwrap_bin=str(stub_bw), platform="linux", workspace_root=tmp_path / "ws")
    hid = asyncio.run(backend.create(_os_light_spec()))
    try:
        res = asyncio.run(backend.exec(hid, ["/bin/echo", "ok"], command_id="cmd-seccomp", timeout_sec=5.0))
        assert res.exit_code == 0
        assert "--seccomp " in res.stdout
    finally:
        assert asyncio.run(backend.destroy(hid)) is True
