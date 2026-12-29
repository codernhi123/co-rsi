# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for CommandSession pipe/cancel safety, process scopes, and BoundExternalAgent."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from corsi.contracts.acp import SpawnSpec
from corsi.harness.transport.command import CommandSession
from corsi.substrate.acp.stdio import SubprocessStdioStream
from corsi.substrate.metering.external_agent_meter import BoundExternalAgent
from corsi.substrate.metering.llm_meter import CallContext
from corsi.substrate.process import process_scope
from corsi.substrate.process.supervision import ExecutionUncertain, process_alive


def _agent_config() -> dict:
    return {
        "context": asdict(CallContext("test-run", "worker_usage", "diagnose", scope_id="exec-1")),
        "model": {"provider": "test", "model_name": "test-model"},
        "meter": {},
        "facts": [],
    }


def test_command_session_sandbox_stdio_concurrent_large_io(tmp_path: Path) -> None:
    """Large stdin + immediate echo stdout must not deadlock _prompt_sandbox_stdio."""
    echo_cmd = (
        sys.executable,
        "-u",
        "-c",
        "import sys\nfor line in sys.stdin.buffer:\n    sys.stdout.buffer.write(line)\n    sys.stdout.buffer.flush()\n",
    )
    spec = SpawnSpec(command=echo_cmd, env={}, cwd=tmp_path)

    class _LocalStdioBackend:
        async def open_stdio(self, handle_id: str, command: tuple[str, ...], *, env=None):
            del handle_id
            return await SubprocessStdioStream.spawn(
                SpawnSpec(command=tuple(command), env=dict(env or {}), cwd=tmp_path),
                cwd=tmp_path,
            )

    payload = ("x" * 2047 + "\n") * 200  # ~400 KiB, well above OS pipe buffers

    async def _run() -> tuple[str, str, int]:
        session = CommandSession("cmd-stdio", spec, tmp_path, sandbox=(_LocalStdioBackend(), "h-1"))
        return await session._prompt_sandbox_stdio(session._sandbox[0], "h-1", payload, effective_timeout=10.0)

    output, stderr_text, returncode = asyncio.run(_run())
    assert returncode == 0, stderr_text
    assert len(output) == len(payload)
    assert output == payload


def test_command_session_cancel_terminates_active_local_child(tmp_path: Path) -> None:
    """cancel() must terminate an active local subprocess group spawned by prompt()."""
    pid_file = tmp_path / "child.pid"
    cmd = (
        sys.executable,
        "-c",
        (
            "import os, pathlib, sys, time\n"
            "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()))\n"
            "time.sleep(60)\n"
        ),
        str(pid_file),
    )
    spec = SpawnSpec(command=cmd, env={}, cwd=tmp_path)

    async def _run() -> int:
        session = CommandSession("cmd-cancel", spec, tmp_path)
        task = asyncio.create_task(session.prompt("", timeout_sec=30.0))
        deadline = time.monotonic() + 5.0
        while not pid_file.exists():
            assert time.monotonic() < deadline, "Child process did not write pid file"
            await asyncio.sleep(0.02)
        child_pid = int(pid_file.read_text().strip())
        assert process_alive(child_pid)
        await session.cancel(grace_timeout_sec=0.2)
        await asyncio.wait_for(task, timeout=5.0)
        assert session._active_proc is None
        return child_pid

    child_pid = asyncio.run(_run())
    assert not process_alive(child_pid)


def test_safe_killpg_refuses_recycled_pgid_after_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """Post-wait safe_killpg must not signal a PGID whose leader start time changed."""
    killed: list[tuple[int, int]] = []

    class _FakeProbe:
        def identity(self, pid: int):
            return {"pid": pid, "pgid": pid, "start": "999:000", "zombie": False}

    monkeypatch.setattr(process_scope, "ProcessProbe", _FakeProbe)
    monkeypatch.setattr(os, "killpg", lambda pid, sig: killed.append((pid, sig)))

    assert not process_scope.safe_killpg(4242, {"pid": 4242, "pgid": 4242, "start": "111:222"}, reaped=True)
    assert not process_scope.safe_killpg(4242, None, reaped=True)
    assert killed == []

    # Matching identity is permitted.
    assert process_scope.safe_killpg(4242, {"pid": 4242, "pgid": 4242, "start": "999:000"}, reaped=True)
    assert killed == [(4242, signal.SIGKILL)]


def test_register_outer_scope_ignores_already_exited_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fast-exited processes return None from register_outer_scope instead of crashing."""
    scopes = tmp_path / "scopes"
    scopes.mkdir()
    monkeypatch.setenv("CORSI_EXECUTION_SCOPES", str(scopes))

    proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
    proc.wait(timeout=5)

    assert process_scope.register_outer_scope(proc.pid, source="fast-cmd") is None
    assert not (scopes / str(proc.pid)).exists()


def test_register_outer_scope_handles_mid_registration_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If a process exits between initial probe and register(), return None without killpg."""
    scopes = tmp_path / "scopes"
    scopes.mkdir()
    monkeypatch.setenv("CORSI_EXECUTION_SCOPES", str(scopes))

    lookups = iter([{"pid": 5555, "pgid": 5555, "start": "1:1", "zombie": False}, None])

    class _FakeProbe:
        def identity(self, pid: int):
            del pid
            return next(lookups)

    def _fail_register(root, pid, *, source):
        del root, pid, source
        raise ExecutionUncertain("New process scope identity unavailable")

    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(process_scope, "ProcessProbe", _FakeProbe)
    monkeypatch.setattr(process_scope, "register", _fail_register)
    monkeypatch.setattr(os, "killpg", lambda pid, sig: killed.append((pid, sig)))

    assert process_scope.register_outer_scope(5555, source="fast-race") is None
    assert killed == []


def test_confirm_outer_scope_empty_requires_two_consecutive_empty_probes(tmp_path: Path) -> None:
    """confirm_outer_scope_empty must observe two empty probes separated by interval_sec."""
    record = tmp_path / "1234"
    record.write_text(json.dumps({"pid": 1234, "pgid": 1234, "start": "10:20", "source": "test"}))

    class _SequenceProbe:
        def __init__(self, observations):
            self._observations = iter(observations)
            self.timestamps: list[float] = []

        def observe(self, groups):
            self.timestamps.append(time.monotonic())
            return next(self._observations)

    empty_obs = {"backend": "fake", "complete": True, "groups": [1234], "members": []}
    live_obs = {
        "backend": "fake",
        "complete": True,
        "groups": [1234],
        "members": [{"pid": 1234, "pgid": 1234, "start": "10:20", "zombie": False}],
    }
    recycled_obs = {
        "backend": "fake",
        "complete": True,
        "groups": [1234],
        "members": [{"pid": 1234, "pgid": 1234, "start": "99:99", "zombie": False}],
    }

    # First probe live -> False, no confirmation written.
    probe_live = _SequenceProbe([live_obs])
    assert not process_scope.confirm_outer_scope_empty(record, probe=probe_live, interval_sec=0.025)
    assert not json.loads(record.read_text()).get("confirmed_empty")

    # First empty, second live -> False, no confirmation written.
    probe_flaky = _SequenceProbe([empty_obs, live_obs])
    assert not process_scope.confirm_outer_scope_empty(record, probe=probe_flaky, interval_sec=0.025)
    assert not json.loads(record.read_text()).get("confirmed_empty")

    # Recycled leader identity -> False, no confirmation written.
    probe_recycled = _SequenceProbe([recycled_obs])
    assert not process_scope.confirm_outer_scope_empty(record, probe=probe_recycled, interval_sec=0.025)
    assert not json.loads(record.read_text()).get("confirmed_empty")

    # Two consecutive empty probes -> True and confirmed_empty persisted.
    probe_clean = _SequenceProbe([empty_obs, empty_obs])
    assert process_scope.confirm_outer_scope_empty(record, probe=probe_clean, interval_sec=0.025)
    assert len(probe_clean.timestamps) == 2
    assert (probe_clean.timestamps[1] - probe_clean.timestamps[0]) >= 0.02
    assert json.loads(record.read_text())["confirmed_empty"] is True


def test_bound_external_agent_ask_operation_and_error_dicts(tmp_path: Path) -> None:
    """ask() must pass operation='ask' and handle error/output dicts without KeyError."""
    seen_calls: list[dict] = []
    replies = iter(
        [
            {"error": "backend failed"},
            {"output": "from-output"},
            {"text": "from-text"},
            {"content": "from-content", "agent_usage": None, "upstream_gateway": None},
            {},
        ]
    )

    async def _invoke(**kwargs):
        seen_calls.append(kwargs)
        return next(replies)

    agent = BoundExternalAgent(tmp_path, _agent_config(), SimpleNamespace(invoke=_invoke))
    assert agent.ask("one") == ""
    assert agent.ask("two") == "from-output"
    assert agent.ask("three") == "from-text"
    assert agent.ask("four") == "from-content"
    assert agent.ask("five") == ""
    assert [call["operation"] for call in seen_calls] == ["ask"] * 5
    assert agent.meter.summary()["incomplete_usage"] == 5


def test_bound_external_agent_thread_safe_meter_updates(tmp_path: Path) -> None:
    """Concurrent threads calling ask() must serialize meter updates without losing facts."""
    active_lock_holders = 0
    max_concurrent_saves = 0
    check_guard = threading.Lock()

    async def _invoke(**kwargs):
        del kwargs
        await asyncio.sleep(0.005)
        return {
            "output": "ok",
            "agent_usage": {
                "complete": True,
                "call_count": 1,
                "model": "test-model",
                "usage": {"input_tokens": 3, "output_tokens": 2},
            },
        }

    agent = BoundExternalAgent(tmp_path, _agent_config(), SimpleNamespace(invoke=_invoke))
    original_save = agent.meter.save

    def _tracked_save(fact):
        nonlocal active_lock_holders, max_concurrent_saves
        with check_guard:
            active_lock_holders += 1
            max_concurrent_saves = max(max_concurrent_saves, active_lock_holders)
        try:
            time.sleep(0.005)
            return original_save(fact)
        finally:
            with check_guard:
                active_lock_holders -= 1

    agent.meter.save = _tracked_save

    num_calls = 12
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda i: agent.ask(f"prompt-{i}"), range(num_calls)))

    assert results == ["ok"] * num_calls
    assert max_concurrent_saves == 1
    summary = agent.meter.summary()
    assert summary["known_calls"] == num_calls
    assert summary["known_tokens"] == num_calls * 5
    assert summary["incomplete_usage"] == 0
