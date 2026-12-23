# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Host OS/binary live_env tests for Darwin Seatbelt sandbox-exec and real tmux TerminalSession."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from corsi.substrate.sandbox.backends.protocol import SandboxSpec, SandboxUnavailableError
from corsi.substrate.sandbox.backends.seatbelt_darwin import SeatbeltDarwinBackend
from corsi.substrate.sandbox.terminal_session import TerminalSession

pytestmark = pytest.mark.live_env


def _pid_alive(pid: int) -> bool:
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


def test_seatbelt_real_execution_on_darwin(tmp_path: Path) -> None:
    if sys.platform != "darwin":
        pytest.skip("SeatbeltDarwinBackend execution test requires darwin")

    probe = subprocess.run(
        ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", "/bin/echo", "ok"],
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0 and "sandbox_apply" in probe.stderr and "Operation not permitted" in probe.stderr:
        backend = SeatbeltDarwinBackend()
        with pytest.raises(SandboxUnavailableError, match="Operation not permitted"):
            asyncio.run(backend.preflight("os_light"))
        pytest.skip("Outer macOS sandbox forbids nested sandbox_apply (Operation not permitted)")

    backend = SeatbeltDarwinBackend(workspace_root=tmp_path / "sb_work")
    asyncio.run(backend.preflight("os_light"))

    outside_file = tmp_path / "outside_escape.txt"
    spec = SandboxSpec(
        run_id="run-os",
        execution_id="exec-os",
        role="candidate",
        isolation_level="os_light",
        network_mode="no-network",
        cpu_quota_cores=2,
        memory_limit_bytes=256 * 1024 * 1024,
        pids_limit=128,
        denied_paths=(".git/hooks/pre-commit",),
    )
    hid = asyncio.run(backend.create(spec))
    try:
        ok_res = asyncio.run(
            backend.exec(
                hid,
                ["/bin/sh", "-c", "echo inside > allowed.txt && cat allowed.txt"],
                command_id="sb-ok",
                timeout_sec=5.0,
            )
        )
        assert ok_res.exit_code == 0
        assert "inside" in ok_res.stdout

        hook_res = asyncio.run(
            backend.exec(
                hid,
                ["/bin/sh", "-c", "/bin/mkdir -p .git/hooks && echo pwned > .git/hooks/pre-commit"],
                command_id="sb-denied-rel",
                timeout_sec=5.0,
            )
        )
        assert hook_res.exit_code != 0

        esc_res = asyncio.run(
            backend.exec(
                hid,
                ["/usr/bin/touch", str(outside_file)],
                command_id="sb-esc",
                timeout_sec=5.0,
            )
        )
        assert esc_res.exit_code != 0
        assert not outside_file.exists()

        marker = f"corsi_grandchild_{os.getpid()}"
        to_res = asyncio.run(
            backend.exec(
                hid,
                ["/bin/sh", "-c", f"/bin/sleep 30 #{marker}"],
                command_id="sb-timeout",
                timeout_sec=0.15,
            )
        )
        assert to_res.timed_out is True
        assert to_res.exit_code == 124
    finally:
        assert asyncio.run(backend.destroy(hid)) is True


def test_terminal_session_persists_cwd_and_env(tmp_path: Path) -> None:
    subdir = tmp_path / "workspace" / "nested"
    subdir.mkdir(parents=True)

    async def scenario() -> None:
        session = TerminalSession(tmp_path / "sess", env={"INITIAL_KEY": "alpha"})
        try:
            res1 = await session.exec(
                f"cd '{subdir}' && export PERSIST_VAR='beta_42'",
                command_id="cmd-cd",
                timeout_sec=5.0,
            )
            assert res1.exit_code == 0
            assert res1.timed_out is False

            res2 = await session.exec(
                "pwd && printf '%s:%s\\n' \"$INITIAL_KEY\" \"$PERSIST_VAR\"",
                command_id="cmd-check",
                timeout_sec=5.0,
            )
            assert res2.exit_code == 0
            lines = res2.stdout.strip().splitlines()
            assert Path(lines[0]).resolve() == subdir.resolve()
            assert lines[1] == "alpha:beta_42"
        finally:
            await session.aclose()

    asyncio.run(scenario())


def test_terminal_session_hard_timeout_kills_grandchild_and_recovers(tmp_path: Path) -> None:
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    pid_file = tmp_path / "grandchild.pid"

    async def scenario() -> None:
        session = TerminalSession(tmp_path / "sess")
        try:
            res_cd = await session.exec(
                f"cd '{work_dir}' && export STAY_VAR='still_here'",
                command_id="cmd-prep",
                timeout_sec=5.0,
            )
            assert res_cd.exit_code == 0

            cmd = [
                sys.executable,
                "-c",
                (
                    "import subprocess, time; "
                    "p = subprocess.Popen(['sleep', '60']); "
                    f"open({str(pid_file)!r}, 'w').write(str(p.pid)); "
                    "time.sleep(60)"
                ),
            ]
            res_timeout = await session.exec(cmd, command_id="cmd-hard-to", timeout_sec=0.5)
            assert res_timeout.timed_out is True
            assert res_timeout.exit_code == 124
            assert pid_file.exists()
            assert not _pid_alive(int(pid_file.read_text(encoding="utf-8").strip()))

            res_after = await session.exec(
                "pwd && echo \"$STAY_VAR\"",
                command_id="cmd-after-kill",
                timeout_sec=5.0,
            )
            assert res_after.exit_code == 0
            assert res_after.timed_out is False
            lines = res_after.stdout.strip().splitlines()
            assert Path(lines[0]).resolve() == work_dir.resolve()
            assert lines[1] == "still_here"
        finally:
            await session.aclose()

    asyncio.run(scenario())


def test_terminal_session_no_change_timeout_vs_active_output(tmp_path: Path) -> None:
    async def scenario() -> None:
        session = TerminalSession(tmp_path / "sess")
        try:
            active_cmd = [
                sys.executable,
                "-c",
                "import time; [print(f'tick-{i}', flush=True) or time.sleep(0.12) for i in range(5)]",
            ]
            res_active = await session.exec(
                active_cmd,
                command_id="cmd-active",
                timeout_sec=5.0,
                no_change_timeout_sec=0.35,
            )
            assert res_active.timed_out is False
            assert res_active.exit_code == 0
            assert "tick-4" in res_active.stdout

            started = time.monotonic()
            stalled_cmd = [
                sys.executable,
                "-c",
                "import time; print('waiting...', flush=True); time.sleep(30)",
            ]
            res_stalled = await session.exec(
                stalled_cmd,
                command_id="cmd-stalled",
                timeout_sec=10.0,
                no_change_timeout_sec=0.35,
            )
            elapsed = time.monotonic() - started
            assert res_stalled.timed_out is True
            assert res_stalled.exit_code == 124
            assert "waiting..." in res_stalled.stdout
            assert elapsed < 3.0

            res_follow = await session.exec("echo alive", command_id="cmd-follow", timeout_sec=5.0)
            assert res_follow.exit_code == 0
            assert res_follow.stdout.strip() == "alive"
        finally:
            await session.aclose()

    asyncio.run(scenario())


def test_terminal_session_close_terminates_server_and_cleans_socket(tmp_path: Path) -> None:
    sess_dir = tmp_path / "sess"
    session = TerminalSession(sess_dir)
    socket_path = sess_dir / "tmux.sock"
    server_pid = session._server_pid
    assert socket_path.exists()
    assert server_pid is not None
    assert _pid_alive(server_pid)

    res = session.exec_sync("echo ready", command_id="cmd-sync", timeout_sec=5.0)
    assert res.exit_code == 0
    assert res.stdout.strip() == "ready"

    session.close()
    assert not socket_path.exists()
    assert not _pid_alive(server_pid)
    session.close()


def test_liteagent_persistent_shell_preserves_state_without_polluting_workdir(tmp_path: Path) -> None:
    import json as _json
    from types import SimpleNamespace

    from corsi.harness.liteagent.resources.tools.shell import PersistentShell, shell

    work = tmp_path / "workspace"
    subdir = work / "sub"
    subdir.mkdir(parents=True)

    async def scenario() -> None:
        with PersistentShell(work) as persistent_shell:
            ctx = SimpleNamespace(working_dir=work, persistent_shell=persistent_shell)
            inv1 = SimpleNamespace(id="call-1", context=ctx)
            out1 = _json.loads(await shell({"command": "cd sub && export CORSI_PERSIST_VAR=ok_42"}, inv1))
            assert out1["exit_code"] == 0

            inv2 = SimpleNamespace(id="call-2", context=ctx)
            probe_cmd = 'printf "%s|%s" "$CORSI_PERSIST_VAR" "$(basename "$(pwd)")"'
            out2 = _json.loads(await shell({"command": probe_cmd}, inv2))
            assert out2["exit_code"] == 0
            assert out2["output"] == "ok_42|sub"

            inv3 = SimpleNamespace(id="call-3", context=ctx)
            out3 = _json.loads(await shell({"command": "pwd", "cwd": "."}, inv3))
            assert out3["exit_code"] == 0
            assert Path(out3["output"].strip()).resolve() == work.resolve()
            assert not (work / ".corsi_terminal_session").exists()
        assert persistent_shell._session is None
        assert persistent_shell._tmpdir is None

    asyncio.run(scenario())
