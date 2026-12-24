# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for CommandTransport local subprocess and SandboxBackend.exec paths."""

from __future__ import annotations

import asyncio
import sys
from typing import Any

import pytest

from corsi.contracts.acp import AgentEvent, SpawnSpec, TransportInterruptedError
from corsi.harness.transport.command import CommandTransport
from corsi.substrate.sandbox.backends.protocol import ExecResult


class _FakeSandboxBackend:
    def __init__(self, result: ExecResult) -> None:
        self._result = result
        self.calls: list[dict[str, Any]] = []

    async def exec(
        self,
        handle_id: str,
        argv: tuple[str, ...],
        *,
        command_id: str,
        timeout_sec: float,
        no_change_timeout_sec: float | None = None,
    ) -> ExecResult:
        self.calls.append(
            {
                "handle_id": handle_id,
                "argv": tuple(argv),
                "command_id": command_id,
                "timeout_sec": timeout_sec,
                "no_change_timeout_sec": no_change_timeout_sec,
            }
        )
        return self._result


@pytest.mark.unit
def test_command_transport_sandbox_exec_matches_protocol(tmp_path):
    ok_backend = _FakeSandboxBackend(
        ExecResult(
            command_id="cid-1",
            exit_code=0,
            stdout="hello sandbox",
            stderr="warn line",
            duration_ms=12,
            peak_memory_bytes=None,
            timed_out=False,
        )
    )
    err_backend = _FakeSandboxBackend(
        ExecResult(
            command_id="cid-2",
            exit_code=2,
            stdout="partial",
            stderr="boom",
            duration_ms=5,
            peak_memory_bytes=None,
            timed_out=False,
        )
    )

    async def scenario() -> None:
        events: list[AgentEvent] = []
        session = await CommandTransport.open_session(
            SpawnSpec(command=("echo", "hi")),
            cwd=tmp_path,
            sandbox=(ok_backend, "handle-99"),
        )
        turn = await session.prompt("", on_event=events.append, timeout_sec=12.5)
        assert turn.output_text == "hello sandbox"
        assert turn.stop_reason == "end_turn"
        assert len(events) == 1
        assert events[0].payload == {"text": "hello sandbox", "stderr": "warn line"}
        assert len(ok_backend.calls) == 1
        call = ok_backend.calls[0]
        assert call["handle_id"] == "handle-99"
        assert call["argv"] == ("echo", "hi")
        assert call["timeout_sec"] == 12.5
        assert call["command_id"].startswith(session.session_id)

        err_session = await CommandTransport.open_session(
            SpawnSpec(command=("false",)),
            cwd=tmp_path,
            sandbox=(err_backend, "handle-100"),
        )
        err_turn = await err_session.prompt("")
        assert err_turn.stop_reason == "error"
        assert err_turn.output_text == "partial"
        assert err_backend.calls[0]["timeout_sec"] > 0

        # Non-StdioCapable backends fail closed when stdin or env would be dropped.
        with pytest.raises(ValueError, match="StdioCapable"):
            await session.prompt("would be dropped")
        env_session = await CommandTransport.open_session(
            SpawnSpec(command=("echo", "hi"), env={"FOO": "bar"}),
            cwd=tmp_path,
            sandbox=(ok_backend, "handle-99"),
        )
        with pytest.raises(ValueError, match="StdioCapable"):
            await env_session.prompt("")

    asyncio.run(scenario())


@pytest.mark.unit
def test_command_transport_sandbox_stdio_capable_preserves_stdin_and_env(tmp_path):
    class _FakeStream:
        def __init__(self, output: bytes, *, stderr_tail: str = "", returncode: int = 0) -> None:
            self._lines = [output] if output else []
            self.written: list[bytes] = []
            self.finished = False
            self.closed = False
            self.stderr_tail = stderr_tail
            self.returncode = returncode

        async def write_line(self, line: bytes) -> None:
            self.written.append(line)

        async def finish_stdin(self) -> None:
            self.finished = True

        async def read_line(self) -> bytes | None:
            if not self._lines:
                return None
            return self._lines.pop(0)

        async def close(self) -> None:
            self.closed = True

    class _FakeStdioBackend:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []
            self.stream = _FakeStream(b"echo-ok", stderr_tail="s-err", returncode=0)

        async def open_stdio(self, handle_id: str, argv: tuple[str, ...], *, env=None):
            self.calls.append({"handle_id": handle_id, "argv": tuple(argv), "env": dict(env or {})})
            return self.stream

    async def scenario() -> None:
        backend = _FakeStdioBackend()
        session = await CommandTransport.open_session(
            SpawnSpec(command=("cat",), env={"TOKEN_FLAG": "present"}),
            cwd=tmp_path,
            sandbox=(backend, "h-stdio"),
        )
        turn = await session.prompt("hello-stdin", timeout_sec=5.0)
        assert turn.output_text == "echo-ok"
        assert turn.stop_reason == "end_turn"
        assert backend.calls == [{"handle_id": "h-stdio", "argv": ("cat",), "env": {"TOKEN_FLAG": "present"}}]
        assert backend.stream.written == [b"hello-stdin"]
        assert backend.stream.finished is True
        assert backend.stream.closed is True

    asyncio.run(scenario())


@pytest.mark.unit
def test_command_transport_sandbox_timeout_raises_interrupted(tmp_path):
    timeout_backend = _FakeSandboxBackend(
        ExecResult(
            command_id="cid-timeout",
            exit_code=124,
            stdout="",
            stderr="Execution timed out",
            duration_ms=100,
            peak_memory_bytes=None,
            timed_out=True,
        )
    )

    async def scenario() -> None:
        session = await CommandTransport.open_session(
            SpawnSpec(command=("sleep", "10")),
            cwd=tmp_path,
            sandbox=(timeout_backend, "handle-timeout"),
        )
        with pytest.raises(TransportInterruptedError, match="timed out after 0.5s"):
            await session.prompt("", timeout_sec=0.5)

    asyncio.run(scenario())


@pytest.mark.unit
def test_command_transport_local_subprocess_preserves_stdin_env_and_timeout(tmp_path):
    script = (
        "import os, sys; "
        "data = sys.stdin.read(); "
        "print(f'{data}:{os.environ.get(\"MY_FLAG\", \"\")}', end=''); "
        "sys.stderr.write('err-ok')"
    )

    async def scenario() -> None:
        events: list[AgentEvent] = []
        session = await CommandTransport.open_session(
            SpawnSpec(command=(sys.executable, "-c", script), env={"MY_FLAG": "yes"}),
            cwd=tmp_path,
        )
        turn = await session.prompt("ping", on_event=events.append, timeout_sec=5.0)
        assert turn.output_text == "ping:yes"
        assert turn.stop_reason == "end_turn"
        assert events[0].payload == {"text": "ping:yes", "stderr": "err-ok"}

        slow_session = await CommandTransport.open_session(
            SpawnSpec(command=(sys.executable, "-c", "import time; time.sleep(5)")),
            cwd=tmp_path,
        )
        with pytest.raises(TransportInterruptedError, match="timed out after 0.2s"):
            await slow_session.prompt("wait", timeout_sec=0.2)

    asyncio.run(scenario())
