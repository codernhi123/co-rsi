# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Subprocess stdio stream and streaming redacted ACP wire logger."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from corsi.contracts.acp import SpawnSpec
from corsi.substrate.process.supervision import ExecutionUncertain, minimal_environment, process_alive

DEFAULT_STREAM_LIMIT = 16 * 1024 * 1024
_STDERR_TAIL_LIMIT = 64 * 1024
_REDACTED = "***REDACTED***"
_SECRET_KEY_FRAGMENTS = (
    "api_key",
    "apikey",
    "authorization",
    "access_token",
    "token",
    "password",
    "secret",
    "credential",
)


_USAGE_METRIC_KEYS = frozenset(
    {
        "inputtokens",
        "outputtokens",
        "totaltokens",
        "cachedreadtokens",
        "cachedwritetokens",
        "thoughttokens",
        "reasoningtokens",
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "cached_tokens",
        "cache_tokens",
        "prompt_tokens",
        "completion_tokens",
        "max_tokens",
    }
)


def _is_secret_key(key: str) -> bool:
    lowered = key.lower()
    if lowered in _USAGE_METRIC_KEYS:
        return False
    return any(fragment in lowered for fragment in _SECRET_KEY_FRAGMENTS)


def _is_numeric_usage_value(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _redact(value: Any) -> Any:
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        redact_env_value = (
            "name" in value
            and "value" in value
            and isinstance(value.get("name"), str)
            and _is_secret_key(str(value["name"]))
        )
        for key, item in value.items():
            key_str = str(key)
            redact_field = redact_env_value and key_str == "value"
            redact_non_numeric_usage = (
                key_str.lower() in _USAGE_METRIC_KEYS and not _is_numeric_usage_value(item)
            )
            if redact_field or _is_secret_key(key_str) or redact_non_numeric_usage:
                cleaned[key_str] = _REDACTED
            else:
                cleaned[key_str] = _redact(item)
        return cleaned
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


class WireLogger:
    """Append-only streaming JSONL logger for raw ACP frames with secret redaction."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = self.path.open("a", encoding="utf-8")

    def log(self, direction: str, payload: Any) -> None:
        """Persist one redacted ACP frame immediately to disk."""
        if self._handle.closed:
            return
        record = {
            "ts": time.time(),
            "direction": direction,
            "payload": _redact(payload),
        }
        self._handle.write(json.dumps(record, separators=(",", ":"), ensure_ascii=False) + "\n")
        self._handle.flush()

    def close(self) -> None:
        """Close the underlying log file handle idempotently."""
        if not self._handle.closed:
            self._handle.close()


class SubprocessStdioStream:
    """Managed POSIX-session subprocess implementing the StdioStream protocol."""

    def __init__(
        self,
        process: asyncio.subprocess.Process,
        *,
        scope_record: Path | None = None,
        identity: dict[str, Any] | None = None,
    ) -> None:
        self.process = process
        self._scope_record = scope_record
        self._identity = identity
        self._closed = False
        self._write_lock = asyncio.Lock()
        self._stderr_tail = bytearray()
        self._stderr_task: asyncio.Task[None] | None = None
        if process.stderr is not None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop is not None:
                self._stderr_task = loop.create_task(self._drain_stderr(process.stderr))

    async def _drain_stderr(self, stderr: asyncio.StreamReader) -> None:
        """Continuously drain stderr into a bounded tail buffer to prevent pipe deadlocks."""
        try:
            while True:
                chunk = await stderr.read(4096)
                if not chunk:
                    return
                self._stderr_tail.extend(chunk)
                if len(self._stderr_tail) > _STDERR_TAIL_LIMIT:
                    del self._stderr_tail[: len(self._stderr_tail) - _STDERR_TAIL_LIMIT]
        except OSError:
            return

    @property
    def stderr_tail(self) -> str:
        """Return the last up to 64 KiB captured from child stderr."""
        return self._stderr_tail.decode("utf-8", errors="replace")

    @classmethod
    async def spawn(
        cls,
        spawn_spec: SpawnSpec,
        *,
        cwd: Path | None = None,
        inherit_env: bool = False,
    ) -> SubprocessStdioStream:
        """Spawn a child process in its own POSIX session with piped stdio."""
        if not spawn_spec.command:
            raise ValueError("SpawnSpec.command must not be empty")
        from corsi.substrate.process.process_scope import (
            async_admission,
            register_outer_scope,
            safe_killpg,
            safe_process_identity,
        )

        env = dict(os.environ) if inherit_env else minimal_environment()
        env.update({str(k): str(v) for k, v in spawn_spec.env.items()})
        target_cwd = cwd or spawn_spec.cwd
        outer_scopes = Path(os.environ["CORSI_EXECUTION_SCOPES"]) if os.environ.get("CORSI_EXECUTION_SCOPES") else None
        scope_record: Path | None = None
        identity: dict[str, Any] | None = None
        async with async_admission(outer_scopes):
            process = await asyncio.create_subprocess_exec(
                *spawn_spec.command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(target_cwd) if target_cwd is not None else None,
                env=env,
                start_new_session=True,
                limit=DEFAULT_STREAM_LIMIT,
            )
            identity = safe_process_identity(process.pid)
            try:
                scope_record = register_outer_scope(process.pid, source="acp-stdio")
            except BaseException:
                safe_killpg(process.pid, identity, signal.SIGKILL, reaped=process.returncode is not None)
                with contextlib.suppress(OSError):
                    await process.wait()
                raise
        return cls(process, scope_record=scope_record, identity=identity)

    @property
    def pid(self) -> int:
        return self.process.pid

    @property
    def returncode(self) -> int | None:
        return self.process.returncode

    async def write_line(self, line: bytes) -> None:
        """Write one raw NDJSON line and flush immediately."""
        if self._closed or self.process.stdin is None or self.process.stdin.is_closing():
            raise ConnectionError("ACP subprocess stdin is closed")
        async with self._write_lock:
            self.process.stdin.write(line)
            await self.process.stdin.drain()

    async def finish_stdin(self) -> None:
        """Close stdin cleanly after writing a one-shot request payload."""
        if self.process.stdin is None or self.process.stdin.is_closing():
            return
        async with self._write_lock:
            self.process.stdin.close()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
                await self.process.stdin.wait_closed()

    async def read_line(self) -> bytes | None:
        """Read one line from stdout, returning None on EOF."""
        if self.process.stdout is None:
            return None
        line = await self.process.stdout.readline()
        if not line:
            return None
        return line

    async def terminate_process_group(
        self,
        *,
        grace_timeout_sec: float = 0.0,
        verify_timeout_sec: float = 1.0,
    ) -> None:
        """Force-terminate the POSIX process group and confirm process exit."""
        from corsi.substrate.process.process_scope import (
            confirm_outer_scope_empty,
            safe_killpg,
            safe_process_identity,
        )

        if self._identity is None and self.process.returncode is None:
            self._identity = safe_process_identity(self.process.pid)
        if self.process.returncode is None and grace_timeout_sec > 0:
            try:
                await asyncio.wait_for(self.process.wait(), timeout=grace_timeout_sec)
            except TimeoutError:
                pass
        if self.process.returncode is None:
            safe_killpg(self.process.pid, self._identity, signal.SIGKILL, reaped=False)
            try:
                await asyncio.wait_for(self.process.wait(), timeout=verify_timeout_sec)
            except TimeoutError:
                pass
        else:
            safe_killpg(self.process.pid, self._identity, signal.SIGKILL, reaped=True)
        deadline = time.monotonic() + max(0.0, verify_timeout_sec)
        while True:
            if self.process.returncode is not None and self._identity is not None:
                current = safe_process_identity(self.process.pid)
                if current is not None and current.get("start") != self._identity.get("start"):
                    return
            group_alive = False
            try:
                os.killpg(self.process.pid, 0)
                group_alive = True
            except ProcessLookupError:
                group_alive = False
            except PermissionError:
                group_alive = True
            except OSError:
                group_alive = False
            if not process_alive(self.process.pid) and not group_alive:
                if self._scope_record is None or not self._scope_record.exists():
                    return
                if confirm_outer_scope_empty(self._scope_record):
                    return
            if time.monotonic() >= deadline:
                raise ExecutionUncertain(f"Failed to confirm termination of ACP subprocess pid={self.process.pid}")
            await asyncio.sleep(0.02)

    async def close(self) -> None:
        """Close stdin and ensure the child process group is stopped."""
        if self._closed:
            return
        self._closed = True
        if self.process.stdin is not None and not self.process.stdin.is_closing():
            self.process.stdin.close()
        try:
            await self.terminate_process_group(grace_timeout_sec=0.2)
        finally:
            if self._stderr_task is not None:
                self._stderr_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._stderr_task
                self._stderr_task = None
