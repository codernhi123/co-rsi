# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Persistent tmux-backed TerminalSession with isolated process groups and dual watchdog."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path

from corsi.substrate.sandbox.backends.protocol import ExecResult

_RUNNER_SOURCE = r"""\
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

IGNORED_ENV = frozenset({"PWD", "OLDPWD", "SHLVL", "_"})


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def main() -> int:
    job_dir = Path(sys.argv[1])
    spec = json.loads((job_dir / "cmd.json").read_text(encoding="utf-8"))
    mode = spec["mode"]
    command = spec["command"]
    pre_cwd = os.getcwd()
    pre_env = dict(os.environ)

    stdout_path = job_dir / "stdout.log"
    stderr_path = job_dir / "stderr.log"
    pgid_path = job_dir / "pgid"
    done_path = job_dir / "done"
    post_cwd_path = job_dir / "post_cwd"
    post_env_path = job_dir / "post_env.json"

    if mode == "shell":
        env_dump_code = "import json, os, sys; open(sys.argv[1], 'w').write(json.dumps(dict(os.environ)))"
        trap_cmd = (
            "__corsi_on_exit() {\n"
            "  __corsi_rc=$?\n"
            f"  pwd > {shlex.quote(str(post_cwd_path))}\n"
            f"  {shlex.quote(sys.executable)} -c {shlex.quote(env_dump_code)} "
            f"{shlex.quote(str(post_env_path))}\n"
            '  exit "$__corsi_rc"\n'
            "}\n"
            "trap __corsi_on_exit EXIT\n"
            f"{command}\n"
        )
        script_path = job_dir / "script.sh"
        script_path.write_text(trap_cmd, encoding="utf-8")
        argv = ["/bin/sh", str(script_path)]
    else:
        argv = list(command)

    with open(stdout_path, "wb", buffering=0) as out_f, open(stderr_path, "wb", buffering=0) as err_f:
        proc = subprocess.Popen(
            argv,
            cwd=pre_cwd,
            stdin=subprocess.DEVNULL,
            stdout=out_f,
            stderr=err_f,
            start_new_session=True,
        )
        _atomic_write(pgid_path, str(proc.pid))
        rc = proc.wait()

    if mode == "shell" and post_cwd_path.exists() and post_env_path.exists():
        lines = []
        post_cwd = post_cwd_path.read_text(encoding="utf-8").rstrip("\r\n")
        if post_cwd and post_cwd != pre_cwd:
            lines.append(f"cd -- {shlex.quote(post_cwd)}")
        post_env = json.loads(post_env_path.read_text(encoding="utf-8"))
        for key, val in post_env.items():
            if key in IGNORED_ENV or not key.isidentifier():
                continue
            if pre_env.get(key) != val:
                lines.append(f"export {key}={shlex.quote(val)}")
        for key in pre_env:
            if key in IGNORED_ENV or not key.isidentifier():
                continue
            if key not in post_env:
                lines.append(f"unset {key}")
        if lines:
            _atomic_write(job_dir / "apply.sh", "\n".join(lines) + "\n")

    _atomic_write(done_path, str(rc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""


def _safe_file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


def _read_pgid(path: Path) -> int | None:
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _kill_and_confirm_pgid(pgid: int, *, confirm_timeout_sec: float = 5.0) -> None:
    """Send SIGKILL to the command's process group and confirm zero members remain."""
    deadline = time.monotonic() + confirm_timeout_sec
    while True:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            return
        except PermissionError:
            return
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Process group {pgid} still has live processes after SIGKILL")
        time.sleep(0.01)


class TerminalSession:
    """Persistent tmux shell session preserving cwd/env across exec() calls with dual watchdog."""

    def __init__(
        self,
        session_dir: Path,
        *,
        env: Mapping[str, str] | None = None,
        session_name: str | None = None,
    ) -> None:
        tmux_bin = shutil.which("tmux")
        if tmux_bin is None:
            raise RuntimeError("tmux executable is required for TerminalSession but was not found on PATH")
        self._tmux_bin = tmux_bin
        self.session_dir = Path(session_dir)
        self.session_dir.mkdir(parents=True, exist_ok=True)
        (self.session_dir / "jobs").mkdir(parents=True, exist_ok=True)
        preferred_socket = self.session_dir / "tmux.sock"
        self._socket_link: Path | None = None
        if len(str(preferred_socket.resolve())) <= 95:
            self._socket_path = preferred_socket
        else:
            digest = hashlib.sha256(str(preferred_socket.resolve()).encode("utf-8")).hexdigest()[:16]
            self._socket_path = Path(f"/tmp/ct_{digest}.sock")
            self._socket_link = preferred_socket
            if self._socket_link.exists() or self._socket_link.is_symlink():
                self._socket_link.unlink(missing_ok=True)
            self._socket_link.symlink_to(self._socket_path)
        self.session_id = session_name or f"corsi-{uuid.uuid4().hex[:12]}"
        self._runner_path = self.session_dir / "_runner.py"
        self._runner_path.write_text(_RUNNER_SOURCE, encoding="utf-8")
        self._exec_lock = asyncio.Lock()
        self._seq = 0
        self._closed = False
        self._server_pid: int | None = None

        launch_env = dict(os.environ)
        if env:
            launch_env.update(env)

        proc = subprocess.run(
            [
                self._tmux_bin,
                "-S",
                str(self._socket_path),
                "new-session",
                "-d",
                "-s",
                self.session_id,
                "-c",
                str(self.session_dir),
                "/bin/sh",
            ],
            env=launch_env,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Failed to start tmux session: {proc.stderr.strip()}")

        pid_probe = self._run_tmux("display-message", "-t", self.session_id, "-p", "#{pid}")
        if pid_probe.returncode == 0 and pid_probe.stdout.strip().isdigit():
            self._server_pid = int(pid_probe.stdout.strip())

        self._wait_pane_ready_sync("init")
        if env:
            export_cmds = [
                f"export {k}={shlex.quote(v)}" for k, v in env.items() if k.isidentifier()
            ]
            if export_cmds:
                self._send_and_wait_marker_sync("; ".join(export_cmds), "init_env")

    def _run_tmux(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [self._tmux_bin, "-S", str(self._socket_path), *args],
            capture_output=True,
            text=True,
            check=False,
        )

    def _send_line_sync(self, line: str) -> None:
        res1 = self._run_tmux("send-keys", "-t", self.session_id, "-l", "--", line)
        if res1.returncode != 0:
            raise RuntimeError(f"tmux send-keys failed: {res1.stderr.strip()}")
        res2 = self._run_tmux("send-keys", "-t", self.session_id, "Enter")
        if res2.returncode != 0:
            raise RuntimeError(f"tmux send-keys Enter failed: {res2.stderr.strip()}")

    def _send_and_wait_marker_sync(self, prefix_cmd: str, tag: str, timeout_sec: float = 5.0) -> None:
        marker = self.session_dir / f".ready_{tag}_{uuid.uuid4().hex[:8]}"
        cmd = f"{prefix_cmd}; : > {shlex.quote(str(marker))}" if prefix_cmd else f": > {shlex.quote(str(marker))}"
        self._send_line_sync(cmd)
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            if marker.exists():
                marker.unlink(missing_ok=True)
                return
            time.sleep(0.01)
        raise RuntimeError(f"Timed out waiting for tmux pane readiness ({tag})")

    def _wait_pane_ready_sync(self, tag: str) -> None:
        self._send_and_wait_marker_sync("", tag)

    async def exec(
        self,
        argv_or_cmd: Sequence[str] | str,
        *,
        command_id: str,
        timeout_sec: float,
        no_change_timeout_sec: float | None = None,
    ) -> ExecResult:
        """Run command inside the persistent tmux pane with hard + no-change dual watchdog."""
        if self._closed:
            raise RuntimeError("TerminalSession is already closed")
        if timeout_sec <= 0:
            raise ValueError("timeout_sec must be positive")
        if no_change_timeout_sec is not None and no_change_timeout_sec <= 0:
            raise ValueError("no_change_timeout_sec must be positive when provided")

        async with self._exec_lock:
            return await self._exec_locked(
                argv_or_cmd,
                command_id=command_id,
                timeout_sec=timeout_sec,
                no_change_timeout_sec=no_change_timeout_sec,
            )

    def exec_sync(
        self,
        argv_or_cmd: Sequence[str] | str,
        *,
        command_id: str,
        timeout_sec: float,
        no_change_timeout_sec: float | None = None,
    ) -> ExecResult:
        """Synchronous convenience wrapper around exec()."""
        return asyncio.run(
            self.exec(
                argv_or_cmd,
                command_id=command_id,
                timeout_sec=timeout_sec,
                no_change_timeout_sec=no_change_timeout_sec,
            )
        )

    async def _exec_locked(
        self,
        argv_or_cmd: Sequence[str] | str,
        *,
        command_id: str,
        timeout_sec: float,
        no_change_timeout_sec: float | None,
    ) -> ExecResult:
        self._seq += 1
        job_dir = self.session_dir / "jobs" / f"{self._seq:06d}_{uuid.uuid4().hex[:8]}"
        job_dir.mkdir(parents=True, exist_ok=True)

        if isinstance(argv_or_cmd, str):
            spec: dict[str, object] = {"mode": "shell", "command": argv_or_cmd}
        else:
            argv = list(argv_or_cmd)
            if not argv:
                raise ValueError("Command sequence must not be empty")
            if argv[0] in {"cd", "export", "unset", "source", "."}:
                spec = {"mode": "shell", "command": shlex.join(argv)}
            else:
                spec = {"mode": "argv", "command": argv}

        (job_dir / "cmd.json").write_text(json.dumps(spec), encoding="utf-8")

        pgid_path = job_dir / "pgid"
        done_path = job_dir / "done"
        stdout_path = job_dir / "stdout.log"
        stderr_path = job_dir / "stderr.log"
        apply_path = job_dir / "apply.sh"
        pane_ready_path = job_dir / "pane_ready"

        pane_cmd = (
            f"{shlex.quote(sys.executable)} {shlex.quote(str(self._runner_path))} "
            f"{shlex.quote(str(job_dir))}; "
            f"if [ -f {shlex.quote(str(apply_path))} ]; then . {shlex.quote(str(apply_path))}; fi; "
            f": > {shlex.quote(str(pane_ready_path))}"
        )
        await asyncio.to_thread(self._send_line_sync, pane_cmd)

        start_at = time.monotonic()
        last_change_at = start_at
        last_size = 0
        cmd_pgid: int | None = None
        timed_out = False
        exit_code = 0

        while True:
            if cmd_pgid is None:
                cmd_pgid = _read_pgid(pgid_path)

            total_size = _safe_file_size(stdout_path) + _safe_file_size(stderr_path)
            if total_size != last_size:
                last_size = total_size
                last_change_at = time.monotonic()

            if done_path.exists():
                await self._wait_pane_ready_file(pane_ready_path, timeout_sec=1.0)
                exit_code = int(done_path.read_text(encoding="utf-8").strip())
                break

            now = time.monotonic()
            hard_expired = (now - start_at) >= timeout_sec
            no_change_expired = (
                no_change_timeout_sec is not None and (now - last_change_at) >= no_change_timeout_sec
            )
            if hard_expired or no_change_expired:
                timed_out = True
                if cmd_pgid is None:
                    cmd_pgid = await self._wait_for_pgid(pgid_path, wait_sec=0.3)
                if cmd_pgid is not None:
                    await asyncio.to_thread(_kill_and_confirm_pgid, cmd_pgid)
                else:
                    await asyncio.to_thread(self._run_tmux, "send-keys", "-t", self.session_id, "C-c")
                await self._recover_pane_after_kill(pane_ready_path)
                exit_code = 124
                break

            await asyncio.sleep(0.015)

        stdout_text = stdout_path.read_text(encoding="utf-8", errors="replace") if stdout_path.exists() else ""
        stderr_text = stderr_path.read_text(encoding="utf-8", errors="replace") if stderr_path.exists() else ""
        duration_ms = max(0, int((time.monotonic() - start_at) * 1000))
        return ExecResult(
            command_id=command_id,
            exit_code=exit_code,
            stdout=stdout_text,
            stderr=stderr_text,
            duration_ms=duration_ms,
            peak_memory_bytes=None,
            timed_out=timed_out,
        )

    @staticmethod
    async def _wait_for_pgid(pgid_path: Path, *, wait_sec: float) -> int | None:
        deadline = time.monotonic() + wait_sec
        while time.monotonic() < deadline:
            pgid = _read_pgid(pgid_path)
            if pgid is not None:
                return pgid
            await asyncio.sleep(0.01)
        return None

    @staticmethod
    async def _wait_pane_ready_file(pane_ready_path: Path, *, timeout_sec: float) -> bool:
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            if pane_ready_path.exists():
                return True
            await asyncio.sleep(0.01)
        return False

    async def _recover_pane_after_kill(self, pane_ready_path: Path) -> None:
        if await self._wait_pane_ready_file(pane_ready_path, timeout_sec=2.0):
            return
        await asyncio.to_thread(self._run_tmux, "send-keys", "-t", self.session_id, "C-c")
        await asyncio.to_thread(self._wait_pane_ready_sync, "recover")

    def close(self) -> None:
        """Terminate the dedicated tmux server, unlink socket, and confirm processes are gone."""
        if self._closed:
            return
        self._closed = True
        try:
            if self._socket_path.exists():
                self._run_tmux("kill-server")

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                still_alive = False
                if self._server_pid is not None:
                    try:
                        os.kill(self._server_pid, 0)
                        still_alive = True
                    except ProcessLookupError:
                        still_alive = False
                if not still_alive:
                    return
                time.sleep(0.02)

            if self._server_pid is not None:
                try:
                    os.kill(self._server_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        finally:
            self._socket_path.unlink(missing_ok=True)
            if self._socket_link is not None:
                self._socket_link.unlink(missing_ok=True)

    @property
    def socket_path(self) -> Path:
        """Return the active tmux Unix socket path."""
        return self._socket_path

    async def aclose(self) -> None:
        await asyncio.to_thread(self.close)

    def __enter__(self) -> TerminalSession:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    async def __aenter__(self) -> TerminalSession:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.aclose()
