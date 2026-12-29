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
        self._active_proc: asyncio.subprocess.Process | None = None
        self._active_proc_identity: dict[str, Any] | None = None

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
            async def _write_stdin() -> None:
                try:
                    if text:
                        await stream.write_line(text.encode("utf-8"))
                except OSError:
                    pass
                finally:
                    finish = getattr(stream, "finish_stdin", None)
                    if callable(finish):
                        with contextlib.suppress(OSError):
                            await finish()
                    else:
                        proc = getattr(stream, "process", None)
                        stdin = getattr(proc, "stdin", None)
                        if stdin is not None and not stdin.is_closing():
                            stdin.close()

            async def _read_stdout() -> None:
                while True:
                    line = await stream.read_line()
                    if line is None:
                        break
                    chunks.append(line)

            async def _exchange() -> int:
                writer = asyncio.create_task(_write_stdin())
                reader = asyncio.create_task(_read_stdout())
                try:
                    await asyncio.gather(writer, reader)
                except BaseException:
                    for task in (writer, reader):
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(writer, reader, return_exceptions=True)
                    raise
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
            from corsi.substrate.process.process_scope import (
                async_admission,
                confirm_outer_scope_empty,
                register_outer_scope,
                safe_killpg,
                safe_process_identity,
            )

            env = minimal_environment()
            env.update({str(k): str(v) for k, v in self._spawn_spec.env.items()})
            outer_env = os.environ.get("CORSI_EXECUTION_SCOPES")
            outer_scopes = Path(outer_env) if outer_env else None
            scope_record: Path | None = None
            proc_identity: dict[str, Any] | None = None
            async with async_admission(outer_scopes):
                proc = await asyncio.create_subprocess_exec(
                    *self._spawn_spec.command,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=str(self._cwd),
                    env=env,
                    start_new_session=True,
                )
                proc_identity = safe_process_identity(proc.pid)
                self._active_proc = proc
                self._active_proc_identity = proc_identity
                try:
                    scope_record = register_outer_scope(proc.pid, source="command-transport")
                except BaseException:
                    safe_killpg(proc.pid, proc_identity, signal.SIGKILL, reaped=proc.returncode is not None)
                    with contextlib.suppress(OSError):
                        await proc.wait()
                    self._active_proc = None
                    self._active_proc_identity = None
                    raise

            async def _drain_and_confirm() -> None:
                from corsi.substrate.process.supervision import process_alive

                nonlocal proc_identity
                if proc_identity is None and proc.returncode is None:
                    proc_identity = safe_process_identity(proc.pid)
                if proc.returncode is None:
                    safe_killpg(proc.pid, proc_identity, signal.SIGTERM, reaped=False)
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except TimeoutError:
                        pass
                safe_killpg(proc.pid, proc_identity, signal.SIGKILL, reaped=proc.returncode is not None)
                if proc.returncode is None:
                    with contextlib.suppress(TimeoutError, OSError):
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                deadline = time.monotonic() + 2.0
                while True:
                    try:
                        os.killpg(proc.pid, 0)
                        group_alive = True
                    except ProcessLookupError:
                        group_alive = False
                    except PermissionError:
                        group_alive = True
                    except OSError:
                        group_alive = False
                    if not process_alive(proc.pid) and not group_alive:
                        if scope_record is None or not scope_record.exists():
                            return
                        if confirm_outer_scope_empty(scope_record):
                            return
                    if time.monotonic() >= deadline:
                        return
                    await asyncio.sleep(0.02)

            try:
                if timeout_sec is not None:
                    stdout_b, stderr_b = await asyncio.wait_for(
                        proc.communicate(text.encode("utf-8")),
                        timeout=timeout_sec,
                    )
                else:
                    stdout_b, stderr_b = await proc.communicate(text.encode("utf-8"))
            except TimeoutError as exc:
                await _drain_and_confirm()
                raise TransportInterruptedError(
                    f"Command prompt timed out after {timeout_sec}s",
                    timed_out=True,
                ) from exc
            except BaseException:
                await _drain_and_confirm()
                raise
            else:
                await _drain_and_confirm()
            finally:
                if self._active_proc is proc:
                    self._active_proc = None
                    self._active_proc_identity = None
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
        from corsi.substrate.process.process_scope import safe_killpg, safe_process_identity

        stream = self._active_stream
        if stream is not None:
            self._active_stream = None
            await stream.close()
        proc = self._active_proc
        proc_identity = self._active_proc_identity
        if proc is not None:
            self._active_proc = None
            self._active_proc_identity = None
            if proc_identity is None and proc.returncode is None:
                proc_identity = safe_process_identity(proc.pid)
            if proc.returncode is None:
                safe_killpg(proc.pid, proc_identity, signal.SIGTERM, reaped=False)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=max(0.0, grace_timeout_sec))
                except TimeoutError:
                    pass
            safe_killpg(proc.pid, proc_identity, signal.SIGKILL, reaped=proc.returncode is not None)
            if proc.returncode is None:
                with contextlib.suppress(TimeoutError, OSError):
                    await asyncio.wait_for(proc.wait(), timeout=2.0)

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
