# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Non-blocking background process-group manager for corsi-mcp run lifecycle tools."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from corsi.substrate.process.supervision import process_alive
from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from

RUN_META_FILENAME = "mcp-run.json"
RUN_LOG_FILENAME = "mcp-run.log"
MAX_TAIL_BYTES = 256 * 1024

CommandBuilder = Callable[[Path, Path], Sequence[str]]


def default_run_command(prepared_recipe: Path, destination: Path) -> tuple[str, ...]:
    """Return the default non-interactive CLI invocation for a prepared experiment."""
    import sys

    # Invoke corsi.cli.main directly (no __main__.py) and target a fresh empty
    # subdirectory so mcp-run.log/mcp-run.json never trigger RunConflict.
    run_output = destination.resolve() / "run"
    argv = [
        sys.executable,
        "-c",
        "from corsi.cli.main import main; raise SystemExit(main())",
        "run",
        "--recipe",
        str(prepared_recipe.resolve()),
        "--output",
        str(run_output),
    ]
    return tuple(argv)


def _atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    return bool(process_alive(pid))


def _signal_group(pid: int, sig: int) -> None:
    if pid <= 0:
        return
    with contextlib.suppress(ProcessLookupError):
        if os.name == "posix":
            os.killpg(pid, sig)
        else:
            os.kill(pid, sig)


def _read_log_tail(log_path: Path, tail_bytes: int) -> str:
    if tail_bytes <= 0 or not log_path.is_file():
        return ""
    bounded = min(tail_bytes, MAX_TAIL_BYTES)
    size = log_path.stat().st_size
    start = max(0, size - bounded)
    with log_path.open("rb") as handle:
        handle.seek(start)
        raw = handle.read(bounded)
    return redact_text(raw.decode("utf-8", errors="replace"), secrets_from())


@dataclass
class _ManagedRun:
    run_id: str
    pid: int
    recipe_path: Path
    destination: Path
    log_path: Path
    meta_path: Path
    started_at: float
    process: subprocess.Popen[bytes]
    stop_requested: bool = False
    finished_at: float | None = None
    exit_code: int | None = None

    def to_meta(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "pid": self.pid,
            "recipe_path": str(self.recipe_path),
            "destination": str(self.destination),
            "log_path": str(self.log_path),
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "exit_code": self.exit_code,
            "stop_requested": self.stop_requested,
        }


class ManagedRunRegistry:
    """In-memory + on-disk registry for detached MCP-launched experiment processes."""

    def __init__(self, *, command_builder: CommandBuilder | None = None) -> None:
        self._command_builder: CommandBuilder = command_builder or default_run_command
        self._lock = threading.Lock()
        self._runs: dict[str, _ManagedRun] = {}

    def start(self, prepared_recipe: Path, destination: Path) -> dict[str, Any]:
        """Launch a detached process group writing directly to mcp-run.log (no pipe deadlock)."""
        dest = destination.resolve()
        dest.mkdir(parents=True, exist_ok=True)
        run_id = f"mcp-run-{uuid.uuid4().hex[:12]}"
        log_path = dest / RUN_LOG_FILENAME
        meta_path = dest / RUN_META_FILENAME
        with self._lock:
            for existing in self._runs.values():
                if existing.destination == dest and existing.process.poll() is None:
                    raise RuntimeError(f"Another MCP run ({existing.run_id}) is still active in {dest}")
            if meta_path.is_file():
                with contextlib.suppress(ValueError, OSError):
                    prior = json.loads(meta_path.read_text(encoding="utf-8"))
                    prior_pid = int(prior.get("pid") or 0)
                    if prior.get("exit_code") is None and _pid_alive(prior_pid):
                        raise RuntimeError(
                            f"Another MCP run ({prior.get('run_id')}) appears active in {dest} (pid={prior_pid})"
                        )
            command = tuple(self._command_builder(prepared_recipe, dest))
            if not command:
                raise ValueError("Run command builder returned an empty command")

            log_handle = log_path.open("wb")
            try:
                proc = subprocess.Popen(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=log_handle,
                    stderr=subprocess.STDOUT,
                    cwd=str(dest),
                    start_new_session=(os.name == "posix"),
                    close_fds=True,
                )
            finally:
                # Close parent FD immediately so only the child holds the log file open.
                log_handle.close()

            managed = _ManagedRun(
                run_id=run_id,
                pid=proc.pid,
                recipe_path=prepared_recipe.resolve(),
                destination=dest,
                log_path=log_path,
                meta_path=meta_path,
                started_at=time.time(),
                process=proc,
            )
            try:
                _atomic_write_json(meta_path, managed.to_meta())
            except BaseException:
                _signal_group(proc.pid, signal.SIGKILL)
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=2.0)
                raise
            self._runs[run_id] = managed
        return {
            "status": "started",
            "run_id": run_id,
            "pid": proc.pid,
            "recipe_path": str(managed.recipe_path),
            "destination": str(dest),
            "log_path": str(log_path),
        }

    @staticmethod
    def _refresh_locked(managed: _ManagedRun) -> tuple[str, int | None]:
        rc = managed.process.poll()
        if rc is None:
            return "running", None
        changed = managed.exit_code is None
        managed.exit_code = rc
        if managed.finished_at is None:
            managed.finished_at = time.time()
        if changed:
            _atomic_write_json(managed.meta_path, managed.to_meta())
        if managed.stop_requested:
            return "stopped", rc
        return ("completed" if rc == 0 else "failed"), rc

    @staticmethod
    def _load_persisted_meta(run_id: str, run_dir: Path) -> tuple[Path, dict[str, Any]]:
        resolved_dir = run_dir.resolve()
        meta_path = resolved_dir / RUN_META_FILENAME
        if not meta_path.is_file():
            raise FileNotFoundError(f"Run metadata not found: {meta_path}")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if meta.get("run_id") != run_id:
            raise ValueError(f"Run metadata id mismatch: expected {run_id!r}, got {meta.get('run_id')!r}")
        return resolved_dir, meta

    @staticmethod
    def _confined_log_path(resolved_dir: Path, meta: dict[str, Any]) -> Path:
        default_log = (resolved_dir / RUN_LOG_FILENAME).resolve()
        raw_log = meta.get("log_path")
        if not raw_log:
            return default_log
        candidate = Path(str(raw_log)).resolve()
        if not candidate.is_relative_to(resolved_dir):
            raise ValueError("Run metadata log_path escapes run_dir")
        return candidate

    def status(
        self,
        run_id: str,
        *,
        run_dir: Path | None = None,
        tail_bytes: int = 4096,
    ) -> dict[str, Any]:
        """Inspect status and redacted log tail for a live or persisted MCP run."""
        with self._lock:
            managed = self._runs.get(run_id)
            if managed is not None:
                state, exit_code = self._refresh_locked(managed)
                return {
                    "status": state,
                    "run_id": managed.run_id,
                    "pid": managed.pid,
                    "exit_code": exit_code,
                    "recipe_path": str(managed.recipe_path),
                    "destination": str(managed.destination),
                    "log_path": str(managed.log_path),
                    "log_tail": _read_log_tail(managed.log_path, tail_bytes),
                }

        if run_dir is None:
            raise KeyError(f"Unknown run_id: {run_id!r} (provide run_dir for cross-session lookup)")
        resolved_dir, meta = self._load_persisted_meta(run_id, run_dir)
        log_path = self._confined_log_path(resolved_dir, meta)

        pid = int(meta.get("pid") or 0)
        exit_code = meta.get("exit_code")
        if exit_code is not None:
            state = "stopped" if meta.get("stop_requested") else ("completed" if exit_code == 0 else "failed")
        elif _pid_alive(pid):
            state = "running"
        else:
            state = "stopped" if meta.get("stop_requested") else "exited"

        return {
            "status": state,
            "run_id": run_id,
            "pid": pid,
            "exit_code": exit_code,
            "recipe_path": meta.get("recipe_path"),
            "destination": meta.get("destination"),
            "log_path": str(log_path),
            "log_tail": _read_log_tail(log_path, tail_bytes),
        }

    def stop(
        self,
        run_id: str,
        *,
        run_dir: Path | None = None,
        timeout_sec: float = 5.0,
    ) -> dict[str, Any]:
        """Stop a managed process group via SIGTERM with SIGKILL escalation on timeout."""
        with self._lock:
            managed = self._runs.get(run_id)
            if managed is not None:
                rc = managed.process.poll()
                if rc is not None:
                    state, final_rc = self._refresh_locked(managed)
                    return {
                        "status": state,
                        "run_id": managed.run_id,
                        "pid": managed.pid,
                        "exit_code": final_rc,
                        "destination": str(managed.destination),
                        "log_path": str(managed.log_path),
                    }
                managed.stop_requested = True
                _signal_group(managed.pid, signal.SIGTERM)
                deadline = time.monotonic() + max(0.05, timeout_sec)
                while time.monotonic() < deadline:
                    rc = managed.process.poll()
                    if rc is not None:
                        break
                    time.sleep(0.05)
                if rc is None:
                    _signal_group(managed.pid, signal.SIGKILL)
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        rc = managed.process.wait(timeout=2.0)
                managed.exit_code = rc
                if managed.finished_at is None:
                    managed.finished_at = time.time()
                _atomic_write_json(managed.meta_path, managed.to_meta())
                return {
                    "status": "stopped",
                    "run_id": managed.run_id,
                    "pid": managed.pid,
                    "exit_code": rc,
                    "destination": str(managed.destination),
                    "log_path": str(managed.log_path),
                }

        if run_dir is None:
            raise KeyError(f"Unknown run_id: {run_id!r}")
        resolved_dir, meta = self._load_persisted_meta(run_id, run_dir)
        log_path = self._confined_log_path(resolved_dir, meta)
        pid = int(meta.get("pid") or 0)
        exit_code = meta.get("exit_code")
        if exit_code is not None:
            state = "stopped" if meta.get("stop_requested") else ("completed" if exit_code == 0 else "failed")
            return {
                "status": state,
                "run_id": run_id,
                "pid": pid,
                "exit_code": exit_code,
                "destination": str(resolved_dir),
                "log_path": str(log_path),
            }
        meta["stop_requested"] = True
        if _pid_alive(pid):
            _signal_group(pid, signal.SIGTERM)
            deadline = time.monotonic() + max(0.05, timeout_sec)
            while time.monotonic() < deadline and _pid_alive(pid):
                time.sleep(0.05)
            if _pid_alive(pid):
                _signal_group(pid, signal.SIGKILL)
        meta["finished_at"] = meta.get("finished_at") or time.time()
        _atomic_write_json(resolved_dir / RUN_META_FILENAME, meta)
        return {
            "status": "stopped",
            "run_id": run_id,
            "pid": pid,
            "exit_code": meta.get("exit_code"),
            "destination": str(resolved_dir),
            "log_path": str(log_path),
        }

    def close(self, *, timeout_sec: float = 2.0) -> None:
        """Stop any still-running background processes owned by this registry."""
        with self._lock:
            active_ids = [
                run_id for run_id, managed in self._runs.items() if managed.process.poll() is None
            ]
        for run_id in active_ids:
            with contextlib.suppress(KeyError, OSError):
                self.stop(run_id, timeout_sec=timeout_sec)
