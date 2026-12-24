# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Thin one-shot CommandTransport for non-ACP command-line adapters."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import time
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from corsi.contracts.acp import (
    AgentEvent,
    McpServerSpec,
    PermissionHandler,
    SpawnSpec,
    TransportInterruptedError,
    TurnResult,
)
from corsi.substrate.process.supervision import minimal_environment

_DEFAULT_SANDBOX_TIMEOUT_SEC = 300.0


class CommandSession:
    """Single-command TransportSession running spawn_spec.command per prompt."""

    def __init__(
        self,
        session_id: str,
        spawn_spec: SpawnSpec,
        cwd: Path,
        *,
        sandbox: tuple[Any, str] | None = None,
    ) -> None:
        self._session_id = session_id
        self._spawn_spec = spawn_spec
        self._cwd = cwd
        self._sandbox = sandbox
        self._active_stream: Any | None = None

    @property
    def session_id(self) -> str:
        return self._session_id

    async def _prompt_sandbox_stdio(
        self,
        backend: Any,
        handle_id: str,
        text: str,
        effective_timeout: float,
    ) -> tuple[str, str, int]:
        stream = await backend.open_stdio(handle_id, self._spawn_spec.command, env=self._spawn_spec.env)
        self._active_stream = stream
        chunks: list[bytes] = []
        try:
            async def _exchange() -> int:
                if text:
                    await stream.write_line(text.encode("utf-8"))
                finish = getattr(stream, "finish_stdin", None)
                if callable(finish):
                    await finish()
                else:
                    proc = getattr(stream, "process", None)
                    stdin = getattr(proc, "stdin", None)
                    if stdin is not None and not stdin.is_closing():
                        stdin.close()
                while True:
                    line = await stream.read_line()
                    if line is None:
                        break
                    chunks.append(line)
                proc = getattr(stream, "process", None)
                if proc is not None:
                    return int(await proc.wait())
                return int(getattr(stream, "returncode", 0) or 0)

            returncode = await asyncio.wait_for(_exchange(), timeout=effective_timeout)
        except TimeoutError as exc:
            raise TransportInterruptedError(
                f"Command prompt timed out after {effective_timeout}s",
                timed_out=True,
            ) from exc
        finally:
            self._active_stream = None
            stderr_text = str(getattr(stream, "stderr_tail", "") or "")
            await stream.close()
        return b"".join(chunks).decode("utf-8", errors="replace"), stderr_text, returncode

    async def prompt(
        self,
        text: str,
        *,
        on_event: Callable[[AgentEvent], None] | None = None,
        timeout_sec: float | None = None,
    ) -> TurnResult:
        if self._sandbox is not None:
            from corsi.substrate.sandbox.backends.protocol import StdioCapable

            backend, handle_id = self._sandbox
            effective_timeout = float(timeout_sec) if timeout_sec is not None else _DEFAULT_SANDBOX_TIMEOUT_SEC
            if isinstance(backend, StdioCapable):
                output, stderr_text, returncode = await self._prompt_sandbox_stdio(
                    backend, handle_id, text, effective_timeout
                )
            else:
                if text or self._spawn_spec.env:
                    raise ValueError(
                        "Sandbox backend does not implement StdioCapable; "
                        "cannot deliver CommandTransport stdin or env safely"
                    )
                command_id = f"{self._session_id}-{uuid.uuid4().hex[:8]}"
                result = await backend.exec(
                    handle_id,
                    self._spawn_spec.command,
                    command_id=command_id,
                    timeout_sec=effective_timeout,
                )
                if result.timed_out:
                    raise TransportInterruptedError(
                        f"Command prompt timed out after {effective_timeout}s",
                        timed_out=True,
                    )
                output = result.stdout
                stderr_text = result.stderr
                returncode = result.exit_code
        else:
            env = minimal_environment()
            env.update({str(k): str(v) for k, v in self._spawn_spec.env.items()})
            proc = await asyncio.create_subprocess_exec(
                *self._spawn_spec.command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(self._cwd),
                env=env,
                start_new_session=True,
            )
            try:
                if timeout_sec is not None:
                    stdout_b, stderr_b = await asyncio.wait_for(
                        proc.communicate(text.encode("utf-8")),
                        timeout=timeout_sec,
                    )
                else:
                    stdout_b, stderr_b = await proc.communicate(text.encode("utf-8"))
            except TimeoutError as exc:
                with contextlib.suppress(ProcessLookupError, OSError):
                    os.killpg(proc.pid, signal.SIGTERM)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except TimeoutError:
                    with contextlib.suppress(ProcessLookupError, OSError):
                        os.killpg(proc.pid, signal.SIGKILL)
                    with contextlib.suppress(OSError):
                        await proc.wait()
                raise TransportInterruptedError(
                    f"Command prompt timed out after {timeout_sec}s",
                    timed_out=True,
                ) from exc
            output = stdout_b.decode("utf-8", errors="replace")
            stderr_text = stderr_b.decode("utf-8", errors="replace")
            returncode = proc.returncode
        event = AgentEvent(
            kind="message",
            payload={"text": output, "stderr": stderr_text},
            timestamp=time.time(),
            step_id="step-1",
        )
        if on_event is not None:
            on_event(event)
        stop_reason = "end_turn" if returncode == 0 else "error"
        return TurnResult(
            output_text=output,
            stop_reason=stop_reason,  # type: ignore[arg-type]
            events=(event,),
            reported_usage=None,
        )

    async def cancel(self, *, grace_timeout_sec: float = 3.0) -> None:
        del grace_timeout_sec
        stream = self._active_stream
        if stream is not None:
            self._active_stream = None
            await stream.close()

    async def close(self) -> None:
        await self.cancel()


class CommandTransport:
    """Transport slot for batch CLI adapters that do not speak ACP."""

    @staticmethod
    async def open_session(
        spawn_spec: SpawnSpec,
        *,
        cwd: Path,
        sandbox: tuple[Any, str] | None = None,
        mcp_servers: Sequence[McpServerSpec] = (),
        permission_handler: PermissionHandler | None = None,
        wire_log_path: Path | None = None,
        resume_session_id: str | None = None,
    ) -> CommandSession:
        del mcp_servers, permission_handler, wire_log_path
        session_id = resume_session_id or f"cmd-{uuid.uuid4().hex[:12]}"
        return CommandSession(session_id, spawn_spec, cwd, sandbox=sandbox)
