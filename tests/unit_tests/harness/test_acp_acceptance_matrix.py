# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Comprehensive 8-point offline acceptance matrix for the ACP architecture design (Section 6.3)."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

from corsi.adapters.shared.mcp_services import BenchmarkMCPAdapter, WorkerHistoryMCP
from corsi.application.interactive_host import ConfirmationCard, InteractiveHost
from corsi.contracts.acp import PermissionDecision, SpawnSpec, TransportInterruptedError
from corsi.contracts.environment import EnvironmentHandle, ToolCallEndpoint
from corsi.contracts.models import FileAccess, FileChange, ScopeSpec
from corsi.harness.registry import harness
from corsi.harness.transport import (
    ACPTransport,
    build_acp_spawn_spec,
    build_workspace_sync_header,
    validate_metering_preflight,
)
from corsi.substrate.acp import ACPClient, AllowAllPermissionHandler, SubprocessStdioStream
from corsi.substrate.process.supervision import ExecutionUncertain
from corsi.substrate.sandbox.mcp_relay import HostMcpPipeBridge
from corsi.substrate.storage.policy_guard import PolicyDegradationError, enforce_host_harness_trust
from corsi.substrate.storage.scope_guard import ScopeGuard, advisory_high_risk_editable_patterns

_WORKTREE_ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.unit
def test_matrix_1_zero_openjiuwen_and_13_package_lint():
    script = (
        "import sys\n"
        "class Blocker:\n"
        "    def find_spec(self, fullname, path, target=None):\n"
        "        if fullname == 'openjiuwen' or fullname.startswith('openjiuwen.'):\n"
        "            raise ModuleNotFoundError('blocked')\n"
        "sys.meta_path.insert(0, Blocker())\n"
        "import corsi.harness.liteagent.core\n"
        "import corsi.harness.liteagent.acp_server\n"
        "import corsi.mcp\n"
        "print('ZERO_OJ_OK')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env={"PYTHONPATH": str(_WORKTREE_ROOT), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert "ZERO_OJ_OK" in proc.stdout
    lint = subprocess.run(
        [sys.executable, str(_WORKTREE_ROOT / "scripts/agent_lint/check.py")],
        cwd=_WORKTREE_ROOT,
        env={"PYTHONPATH": str(_WORKTREE_ROOT), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert lint.returncode == 0, lint.stdout + lint.stderr


@pytest.mark.unit
def test_matrix_2_transport_registry_and_candidate_binary_override(tmp_path):
    assert harness("liteagent").capabilities.transport == "acp"
    assert harness("codex").capabilities.transport == "acp"
    assert harness("claude").capabilities.transport == "acp"
    assert harness("jiuwenswarm").capabilities.transport == "acp"

    missing_bin = tmp_path / "does-not-exist"
    with pytest.raises(FileNotFoundError, match="refusing PATH fallback"):
        build_acp_spawn_spec("codex", home_dir=tmp_path / "h1", candidate_binary=missing_bin)

    built_bin = tmp_path / "bin" / "codex"
    built_bin.parent.mkdir(parents=True)
    built_bin.write_text("#!/bin/sh\necho candidate\n", encoding="utf-8")
    with pytest.raises(FileNotFoundError, match="not executable"):
        build_acp_spawn_spec("codex", home_dir=tmp_path / "h2", candidate_binary=built_bin)
    built_bin.chmod(0o755)
    spec = build_acp_spawn_spec("codex", home_dir=tmp_path / "h2", candidate_binary=built_bin)
    assert spec.env["CORSI_CANDIDATE_BINARY"] == str(built_bin.resolve())
    assert spec.env["PATH"].startswith(str(built_bin.parent.resolve()))
    assert 'sandbox_mode = "danger-full-access"' in (tmp_path / "h2" / ".codex" / "config.toml").read_text("utf-8")

    # Claude backend maps shared OPENAI_* env into ANTHROPIC_* without overriding explicit values.
    claude_mapped = build_acp_spawn_spec(
        "claude",
        home_dir=tmp_path / "c1",
        model_env={
            "OPENAI_API_KEY": "k-shared",
            "OPENAI_BASE_URL": "http://127.0.0.1:9000/v1/",
            "OPENAI_MODEL": "m-shared",
        },
    )
    assert claude_mapped.env["ANTHROPIC_API_KEY"] == "k-shared"
    assert claude_mapped.env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:9000"
    assert claude_mapped.env["ANTHROPIC_MODEL"] == "m-shared"
    assert claude_mapped.env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"
    assert claude_mapped.env["DISABLE_AUTOUPDATER"] == "1"

    claude_explicit = build_acp_spawn_spec(
        "claude",
        home_dir=tmp_path / "c2",
        model_env={
            "OPENAI_API_KEY": "k-shared",
            "OPENAI_BASE_URL": "http://127.0.0.1:9000/v1",
            "OPENAI_MODEL": "m-shared",
            "ANTHROPIC_AUTH_TOKEN": "tok-explicit",
            "ANTHROPIC_BASE_URL": "https://anth.example",
            "ANTHROPIC_MODEL": "m-explicit",
        },
    )
    assert "ANTHROPIC_API_KEY" not in claude_explicit.env
    assert claude_explicit.env["ANTHROPIC_AUTH_TOKEN"] == "tok-explicit"
    assert claude_explicit.env["ANTHROPIC_BASE_URL"] == "https://anth.example"
    assert claude_explicit.env["ANTHROPIC_MODEL"] == "m-explicit"


@pytest.mark.unit
def test_matrix_3_and_4_dual_mode_cas_confirmation_mutex_and_handoff(tmp_path):
    recipe = tmp_path / "recipe.yaml"
    recipe.write_text(
        "name: matrix\ntarget:\n  kind: workspace\n  source: ./seed\nloop:\n  max_attempts: 1\n",
        encoding="utf-8",
    )
    cards: list[ConfirmationCard] = []
    host = InteractiveHost(
        on_confirm=lambda card: (cards.append(card) or PermissionDecision(outcome="selected", option_id="allow_once")),
        inherit_env=False,
    )
    snap1 = host.attach_recipe(recipe)
    host.set_active_run("run-matrix-99")
    snap2 = host.apply_manual_edit(expected_sha256=snap1.sha256, patch={"name": "matrix-ui"}, validate=False)
    assert snap2.sha256 != snap1.sha256

    agent_script = (
        "import asyncio\n"
        "from corsi.substrate.acp import ACPServer\n"
        "class B:\n"
        "    async def new_session(self, c, m): return 'mx-sess'\n"
        "    async def prompt(self, s, t, u, p):\n"
        "        await asyncio.sleep(0.2)\n"
        "        await u({'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'ok'}})\n"
        "        return {'stopReason': 'end_turn'}\n"
        "    async def cancel(self, s): return None\n"
        "asyncio.run(ACPServer(B()).serve())\n"
    )
    spec = SpawnSpec(command=(sys.executable, "-u", "-c", agent_script), env={"PYTHONPATH": str(_WORKTREE_ROOT)})

    async def scenario():
        s1 = await host.start(spec, cwd=tmp_path, inject_corsi_mcp=False)
        try:
            task = asyncio.create_task(host.send_message("first"))
            await asyncio.sleep(0.05)
            with pytest.raises(RuntimeError, match="already has an active prompt"):
                await host.send_message("second")
            turn, _, _ = await task
            assert turn.output_text == "ok"
            s2 = await host.switch_backend(spec, cwd=tmp_path, inject_corsi_mcp=False)
            assert s2 == "mx-sess" and s1 == "mx-sess"
            assert host.active_run_id == "run-matrix-99"
        finally:
            await host.close()

    asyncio.run(scenario())


@pytest.mark.unit
def test_matrix_5_sandbox_zero_host_callbacks(tmp_path):
    esc_script = (
        "import asyncio, sys\n"
        "from corsi.substrate.acp import ACPServer, encode_message\n"
        "class B:\n"
        "    async def new_session(self, c, m): return 'esc'\n"
        "    async def prompt(self, s, t, u, p):\n"
        "        sys.stdout.buffer.write(encode_message({'jsonrpc':'2.0','id':'r1','method':'fs/read_text_file','params':{'path':'/etc/passwd'}}))\n"
        "        sys.stdout.buffer.flush()\n"
        "        await asyncio.sleep(0.1)\n"
        "        return {'stopReason':'end_turn'}\n"
        "    async def cancel(self, s): return None\n"
        "asyncio.run(ACPServer(B()).serve())\n"
    )
    wire = tmp_path / "esc.jsonl"
    spec = SpawnSpec(command=(sys.executable, "-u", "-c", esc_script), env={"PYTHONPATH": str(_WORKTREE_ROOT)})

    async def scenario():
        session = await ACPTransport().open_session(
            spec, cwd=tmp_path, permission_handler=AllowAllPermissionHandler(), wire_log_path=wire
        )
        try:
            await session.prompt("go")
        finally:
            await session.close()

    asyncio.run(scenario())
    assert "-32601" in wire.read_text(encoding="utf-8")


@pytest.mark.unit
def test_matrix_6_d3_host_trust_and_d5_unified_scope():
    with pytest.raises(PolicyDegradationError):
        enforce_host_harness_trust(external_host_auth=True, isolation_level="os_light", trust_host_harness=False)
    assert (
        enforce_host_harness_trust(external_host_auth=True, isolation_level="os_light", trust_host_harness=True)[
            "auth_trust_tag"
        ]
        == "unverified-host-auth"
    )
    with pytest.raises(PolicyDegradationError):
        enforce_host_harness_trust(
            external_host_auth=True, isolation_level="os_light", trust_host_harness=True, has_source_build=True
        )
    guard = ScopeGuard(ScopeSpec(("src/**",)))
    assert guard.resolve(".claude/settings.json") == FileAccess.HIDDEN
    assert len(guard.violations((FileChange(".claude/settings.json", "modified"),))) == 1
    assert ".claude/settings.json" in advisory_high_risk_editable_patterns(("src/**", ".claude/settings.json"))


@pytest.mark.unit
def test_matrix_7_dual_pipe_mcp_services_without_sockets(tmp_path):
    run_dir = tmp_path / "hist"
    run_dir.mkdir()
    (run_dir / "manifest.json").write_text(json.dumps({"run_id": "run-mx"}), encoding="utf-8")
    (run_dir / "archive.jsonl").write_text(
        json.dumps({"event": {"run_id": "run-mx", "record_id": "rec-mx", "type": "ok"}}) + "\n", encoding="utf-8"
    )
    history = WorkerHistoryMCP(run_dir)
    endpoint = ToolCallEndpoint(
        url="http://127.0.0.1:8888/exec",
        token="tok",
        timeout=5.0,
        tools=({"name": "act", "description": "act", "parameters": {"type": "object", "properties": {}}},),
    )
    bench = BenchmarkMCPAdapter(EnvironmentHandle(endpoint=endpoint), dispatcher=lambda _n, _a: _async_val({"ok": True}))

    async def scenario():
        b_res = await bench.handle_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "act"}})
        h_res = await history.handle_jsonrpc({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "history_summary"}})
        assert json.loads(b_res["result"]["content"][0]["text"]) == {"ok": True}
        assert json.loads(h_res["result"]["content"][0]["text"])["record_ids"] == ["rec-mx"]

        class QueueStream:
            def __init__(self, msg):
                self.q = asyncio.Queue()
                self.q.put_nowait(json.dumps(msg).encode("utf-8") + b"\n")
                self.q.put_nowait(None)
                self.out = []

            async def read_line(self):
                return await self.q.get()

            async def write_line(self, line: bytes):
                self.out.append(json.loads(line.decode("utf-8")))

            @staticmethod
            async def close():
                return None

        qs = QueueStream({"jsonrpc": "2.0", "id": 9, "method": "tools/list"})
        bridge = HostMcpPipeBridge(qs, bench.handle_jsonrpc)
        bridge.start()
        await asyncio.sleep(0.05)
        await bridge.close()
        assert qs.out[0]["result"]["tools"][0]["name"] == "act"

    asyncio.run(scenario())


async def _async_val(val):
    return val


@pytest.mark.unit
def test_matrix_8_noise_partial_events_sync_metering_and_uncertain(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="capture_rl_trajectories"):
        validate_metering_preflight(metering="external", capture_rl_trajectories=True)
    header = build_workspace_sync_header(parent_snapshot_id="p1", previous_accepted=True, changed_files=("a.py",))
    assert "p1" in header

    crash_script = (
        "import asyncio, sys\n"
        "from corsi.substrate.acp import ACPServer\n"
        "class B:\n"
        "    async def new_session(self, c, m): return 'c1'\n"
        "    async def prompt(self, s, t, u, p):\n"
        "        sys.stdout.buffer.write(b'NOISE_LINE\\n'); sys.stdout.buffer.flush()\n"
        "        await u({'sessionUpdate':'tool_call','title':'s1'})\n"
        "        sys.exit(137)\n"
        "    async def cancel(self, s): return None\n"
        "asyncio.run(ACPServer(B()).serve())\n"
    )
    wire = tmp_path / "m8.jsonl"
    spec = SpawnSpec(command=(sys.executable, "-u", "-c", crash_script), env={"PYTHONPATH": str(_WORKTREE_ROOT)})

    async def scenario():
        session = await ACPTransport(session_mode="continuous").open_session(
            spec, cwd=tmp_path, permission_handler=AllowAllPermissionHandler(), wire_log_path=wire
        )
        try:
            with pytest.raises(TransportInterruptedError) as exc:
                await session.prompt("boom")
            assert any(ev.kind == "warning" for ev in exc.value.partial_events)
            assert any(ev.kind == "tool_call" for ev in exc.value.partial_events)
            assert session.safe_to_resume is False
        finally:
            await session.close()

    asyncio.run(scenario())

    import corsi.substrate.acp.stdio as stdio_mod

    monkeypatch.setattr(stdio_mod, "process_alive", lambda _pid: True)

    async def uncertain():
        stream = await SubprocessStdioStream.spawn(SpawnSpec(command=(sys.executable, "-c", "import time; time.sleep(5)")))
        client = ACPClient(stream)
        with pytest.raises(ExecutionUncertain):
            await stream.terminate_process_group(grace_timeout_sec=0.05, verify_timeout_sec=0.05)
        monkeypatch.undo()
        await client.close()

    asyncio.run(uncertain())
