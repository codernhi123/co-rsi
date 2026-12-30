# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared base class for POSIX OS-light sandbox backends (bubblewrap and Seatbelt)."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import os
import shutil
import signal
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from corsi.contracts.acp import StdioStream
from corsi.substrate.acp.stdio import DEFAULT_STREAM_LIMIT, SubprocessStdioStream
from corsi.substrate.sandbox import payload

from .protocol import (
    ExecResult,
    SandboxSpec,
    SandboxUnavailableError,
    cpu_quota_env,
)


@dataclass
class _PosixLightHandle:
    handle_id: str
    workspace_dir: Path
    spec: SandboxSpec
    active_pgids: set[int] = field(default_factory=set)
    active_streams: list[StdioStream] = field(default_factory=list)


def _resolve_relative_dest(workspace_dir: Path, dest_dir: str) -> Path:
    if not isinstance(dest_dir, str) or any(ch in dest_dir for ch in ("\\", "\x00", ":")):
        raise ValueError(f"Unsafe dest_dir: {dest_dir!r}")
    ws_resolved = workspace_dir.resolve()
    if dest_dir in ("", ".", "/"):
        return ws_resolved
    if dest_dir.startswith("/"):
        candidate = Path(dest_dir).resolve()
        if candidate != ws_resolved and not candidate.is_relative_to(ws_resolved):
            raise ValueError(f"Absolute dest_dir outside workspace: {dest_dir!r}")
        return candidate
    posix = PurePosixPath(dest_dir)
    if ".." in posix.parts:
        raise ValueError(f"Unsafe dest_dir traversal: {dest_dir!r}")
    target = (ws_resolved / dest_dir).resolve()
    if target != ws_resolved and not target.is_relative_to(ws_resolved):
        raise ValueError(f"dest_dir escapes workspace: {dest_dir!r}")
    return target


class PosixLightSandboxBase:
    """Shared lifecycle, tar transport, env construction, pgid cleanup, and event logging for OS-light backends."""

    _backend_type: str = "posix_light"
    _workspace_prefix: str = "corsi-posix-"
    _realpath_workspace: bool = False
    _default_path: str = "/usr/local/bin:/usr/bin:/bin"

    def __init__(
        self,
        *,
        platform: str | None = None,
        verify_exec_probe: Callable[..., Any] | None = None,
        workspace_root: Path | None = None,
        event_log: Any = None,
    ) -> None:
        self._platform = platform
        self._verify_exec_probe = verify_exec_probe
        self._workspace_root = Path(workspace_root) if workspace_root is not None else None
        self._event_log = event_log
        self._handles: dict[str, _PosixLightHandle] = {}

    def _current_platform(self) -> str:
        return sys.platform if self._platform is None else self._platform

    @staticmethod
    def _read_memory(handle_id: str) -> int | None:
        del handle_id
        return None

    async def _run_custom_verify_probe(self, label: str) -> bool:
        if self._verify_exec_probe is None:
            return False
        try:
            outcome = self._verify_exec_probe()
            if inspect.isawaitable(outcome):
                outcome = await outcome
        except SandboxUnavailableError:
            raise
        except Exception as exc:
            raise SandboxUnavailableError(f"{label} verify_exec probe failed: {exc}") from exc
        if outcome is False:
            raise SandboxUnavailableError(f"{label} verify_exec probe returned False")
        return True

    async def create(self, spec: SandboxSpec) -> str:
        if spec.isolation_level != "os_light":
            raise SandboxUnavailableError(
                f"{type(self).__name__} only supports 'os_light', got {spec.isolation_level!r}"
            )
        if type(spec.cpu_quota_cores) is not int or spec.cpu_quota_cores < 1:
            raise ValueError(f"cpu_quota_cores must be >= 1, got {spec.cpu_quota_cores!r}")
        if type(spec.memory_limit_bytes) is not int or spec.memory_limit_bytes < 1:
            raise ValueError(f"memory_limit_bytes must be >= 1, got {spec.memory_limit_bytes!r}")
        if type(spec.pids_limit) is not int or spec.pids_limit < 1:
            raise ValueError(f"pids_limit must be >= 1, got {spec.pids_limit!r}")

        base_dir = str(self._workspace_root) if self._workspace_root is not None else None
        if self._workspace_root is not None:
            self._workspace_root.mkdir(parents=True, exist_ok=True)
        raw_dir = tempfile.mkdtemp(prefix=self._workspace_prefix, dir=base_dir)
        workspace_dir = Path(os.path.realpath(raw_dir)) if self._realpath_workspace else Path(raw_dir)
        handle_id = uuid.uuid4().hex
        self._handles[handle_id] = _PosixLightHandle(
            handle_id=handle_id,
            workspace_dir=workspace_dir,
            spec=spec,
        )
        return handle_id

    def _get_handle(self, handle_id: str) -> _PosixLightHandle:
        handle = self._handles.get(handle_id)
        if handle is None:
            raise KeyError(f"Unknown sandbox handle: {handle_id!r}")
        return handle

    async def copy_in(self, handle_id: str, tar_stream: bytes, dest_dir: str) -> None:
        handle = self._get_handle(handle_id)
        target = _resolve_relative_dest(handle.workspace_dir, dest_dir)
        target.mkdir(parents=True, exist_ok=True)
        payload.safe_extract_tar(tar_stream, target, allow_nested_git=True)

    async def copy_out(
        self, handle_id: str, paths: Sequence[str], *, allow_nested_git: bool = False
    ) -> tuple[bytes, dict]:
        if allow_nested_git:
            raise NotImplementedError("Full workspace export requires a snapshot backend")
        handle = self._get_handle(handle_id)
        raw = payload.pack_directory_paths(handle.workspace_dir, paths)
        return payload.sanitize_copy_out_tar(raw)

    async def destroy(self, handle_id: str) -> bool:
        handle = self._handles.get(handle_id)
        if handle is None:
            return False
        for stream in list(handle.active_streams):
            with contextlib.suppress(Exception):
                await stream.close()
        handle.active_streams.clear()
        for pgid in list(handle.active_pgids):
            try:
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                handle.active_pgids.discard(pgid)
        if handle.workspace_dir.exists():
            shutil.rmtree(handle.workspace_dir, ignore_errors=False)
        self._handles.pop(handle_id, None)
        return True

    def _build_child_env(self, handle: _PosixLightHandle, command_id: str) -> dict[str, str]:
        env: dict[str, str] = {
            "PATH": os.environ.get("PATH", self._default_path),
            "HOME": str(handle.workspace_dir),
            "TMPDIR": str(handle.workspace_dir),
        }
        env.update(handle.spec.env_whitelist)
        env.update(cpu_quota_env(handle.spec.cpu_quota_cores))
        if handle.spec.network_mode == "egress-gateway":
            proxy_url = handle.spec.effective_egress_endpoint()
            if proxy_url is not None:
                env["HTTP_PROXY"] = proxy_url
                env["HTTPS_PROXY"] = proxy_url
                env["CORSI_EGRESS_PROXY"] = proxy_url
                env.setdefault("OPENAI_BASE_URL", f"{proxy_url.rstrip('/')}/v1")
                env.setdefault("ANTHROPIC_BASE_URL", proxy_url.rstrip("/"))
            if handle.spec.egress_token:
                env.setdefault("OPENAI_API_KEY", handle.spec.egress_token)
                env.setdefault("ANTHROPIC_API_KEY", handle.spec.egress_token)
                env.setdefault("CORSI_EGRESS_TOKEN", handle.spec.egress_token)
            env["CORSI_COMMAND_ID"] = command_id
        return env

    def _record_exec_event(self, handle: _PosixLightHandle, result: ExecResult) -> None:
        if self._event_log is None:
            return
        run_id = getattr(self._event_log, "run_id", None) or handle.spec.run_id
        self._event_log.add(
            {
                "run_id": run_id,
                "execution_id": handle.spec.execution_id,
                "command_id": result.command_id,
                "kind": "sandbox_exec",
                "ts": time.time(),
                "payload": {
                    "backend_type": self._backend_type,
                    "exit_code": result.exit_code,
                    "timed_out": result.timed_out,
                    "duration_ms": result.duration_ms,
                },
            }
        )
        self._event_log.flush()

    async def _exec_wrapped(
        self,
        handle: _PosixLightHandle,
        wrapped_argv: Sequence[str],
        *,
        command_id: str,
        timeout_sec: float,
        env: dict[str, str],
        stderr_validator: Callable[[str], None] | None = None,
        pass_fds: tuple[int, ...] = (),
    ) -> ExecResult:
        started = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            *wrapped_argv,
            cwd=str(handle.workspace_dir),
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            pass_fds=pass_fds,
        )
        pgid = proc.pid
        handle.active_pgids.add(pgid)
        try:
            try:
                stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
                stderr_text = stderr_b.decode("utf-8", errors="replace")
                if stderr_validator is not None:
                    stderr_validator(stderr_text)
                duration_ms = int((time.monotonic() - started) * 1000)
                result = ExecResult(
                    command_id=command_id,
                    exit_code=int(proc.returncode or 0),
                    stdout=stdout_b.decode("utf-8", errors="replace"),
                    stderr=stderr_text,
                    duration_ms=duration_ms,
                    peak_memory_bytes=self._read_memory(handle.handle_id),
                    timed_out=False,
                )
                self._record_exec_event(handle, result)
                return result
            except TimeoutError:
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=2.0)
                except TimeoutError:
                    stdout_b, stderr_b = b"", b""
                duration_ms = int((time.monotonic() - started) * 1000)
                result = ExecResult(
                    command_id=command_id,
                    exit_code=124,
                    stdout=stdout_b.decode("utf-8", errors="replace"),
                    stderr=stderr_b.decode("utf-8", errors="replace"),
                    duration_ms=duration_ms,
                    peak_memory_bytes=self._read_memory(handle.handle_id),
                    timed_out=True,
                )
                self._record_exec_event(handle, result)
                return result
        finally:
            handle.active_pgids.discard(pgid)

    @staticmethod
    async def _open_stdio_wrapped(
        handle: _PosixLightHandle,
        wrapped_argv: Sequence[str],
        *,
        env: Mapping[str, str],
        pass_fds: tuple[int, ...] = (),
        cleanup: Callable[[], None] | None = None,
    ) -> StdioStream:
        proc = await asyncio.create_subprocess_exec(
            *wrapped_argv,
            cwd=str(handle.workspace_dir),
            env=dict(env),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            pass_fds=pass_fds,
            limit=DEFAULT_STREAM_LIMIT,
        )
        stream = SubprocessStdioStream(proc)
        pgid = proc.pid
        handle.active_pgids.add(pgid)
        handle.active_streams.append(stream)
        original_close = stream.close
        cleaned = False

        async def _tracked_close() -> None:
            nonlocal cleaned
            try:
                await original_close()
            finally:
                handle.active_pgids.discard(pgid)
                if stream in handle.active_streams:
                    handle.active_streams.remove(stream)
                if not cleaned:
                    cleaned = True
                    if cleanup is not None:
                        cleanup()

        stream.close = _tracked_close  # type: ignore[method-assign]
        return stream
