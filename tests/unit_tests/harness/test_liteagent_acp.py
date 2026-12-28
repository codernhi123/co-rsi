# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline tests for the zero-openjiuwen LiteAgentCore, MCP client, and ACP server."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from corsi.contracts.acp import McpServerSpec, SpawnSpec
from corsi.harness.liteagent.core import LiteAgentCore, LiteAgentCoreConfig, ToolDefinition
from corsi.substrate.acp import ACPClient, SubprocessStdioStream

_WORKTREE_ROOT = Path(__file__).resolve().parents[3]


class _MockOpenAIState:
    def __init__(self, *, omit_usage: bool = False) -> None:
        self.calls = 0
        self.seen_tools: list[str] = []
        self.seen_tool_results: list[str] = []
        self.omit_usage = omit_usage


def _start_mock_openai(state: _MockOpenAIState) -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return None

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            state.calls += 1
            for tool in body.get("tools") or ():
                fn = tool.get("function") or {}
                if fn.get("name"):
                    state.seen_tools.append(fn["name"])
            for msg in body.get("messages") or ():
                if msg.get("role") == "tool":
                    state.seen_tool_results.append(str(msg.get("content", "")))
            if state.calls == 1:
                payload = {
                    "id": "chatcmpl-1",
                    "object": "chat.completion",
                    "created": 1,
                    "model": body.get("model", "mock"),
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": "Checking catalog.",
                                "tool_calls": [
                                    {
                                        "id": "call-1",
                                        "type": "function",
                                        "function": {
                                            "name": "catalog_list_examples",
                                            "arguments": "{}",
                                        },
                                    }
                                ],
                            },
                        }
                    ],
                }
            else:
                count_preview = "ok"
                if state.seen_tool_results:
                    parsed = json.loads(state.seen_tool_results[-1])
                    count_preview = f"examples={parsed.get('count', 0)}"
                payload = {
                    "id": "chatcmpl-2",
                    "object": "chat.completion",
                    "created": 2,
                    "model": body.get("model", "mock"),
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {
                                "role": "assistant",
                                "content": f"Catalog verified ({count_preview})",
                            },
                        }
                    ],
                }
            if not state.omit_usage:
                payload["usage"] = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
            data = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}/v1"


@pytest.mark.unit
def test_liteagent_core_and_acp_server_import_without_openjiuwen():
    script = (
        "import sys\n"
        "class Blocker:\n"
        "    def find_spec(self, fullname, path, target=None):\n"
        "        if fullname == 'openjiuwen' or fullname.startswith('openjiuwen.'):\n"
        "            raise ModuleNotFoundError('openjiuwen blocked for test')\n"
        "sys.meta_path.insert(0, Blocker())\n"
        "import corsi.harness.liteagent.core\n"
        "import corsi.harness.liteagent.mcp_client\n"
        "import corsi.harness.liteagent.acp_server\n"
        "import corsi.mcp\n"
        "print('IMPORT_OK')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env={"PYTHONPATH": str(_WORKTREE_ROOT), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert "IMPORT_OK" in proc.stdout


@pytest.mark.unit
def test_liteagent_core_preserves_none_usage_when_omitted():
    class FakeCompletions:
        @staticmethod
        async def create(**_kwargs):
            msg = SimpleNamespace(content="hi", tool_calls=[])
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=None)

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
    core = LiteAgentCore(LiteAgentCoreConfig(model="mock"), client=fake_client)

    async def scenario():
        result = await core.run_turn(
            [{"role": "user", "content": "hello"}],
            tools=(ToolDefinition(name="noop", description="no-op"),),
        )
        assert result.output_text == "hi"
        assert result.stop_reason == "end_turn"
        assert result.reported_usage is None

    asyncio.run(scenario())


@pytest.mark.unit
def test_liteagent_acp_end_to_end_with_corsi_mcp_stdio(tmp_path):
    state = _MockOpenAIState()
    server, base_url = _start_mock_openai(state)
    try:
        async def scenario():
            spawn = SpawnSpec(
                command=(
                    sys.executable,
                    "-c",
                    "from corsi.cli import main; raise SystemExit(main(['liteagent-acp', '--model', 'mock', "
                    f"'--base-url', {base_url!r}, '--api-key', 'sk-local', '--max-turns', '4']))",
                ),
                env={"PYTHONPATH": str(_WORKTREE_ROOT), "NO_PROXY": "127.0.0.1,localhost"},
            )
            stream = await SubprocessStdioStream.spawn(spawn, cwd=tmp_path)
            client = ACPClient(stream, wire_log_path=tmp_path / "lite-wire.jsonl")
            try:
                init_res = await client.initialize(timeout_sec=15.0)
                assert init_res["agentInfo"]["name"] == "corsi-liteagent"
                mcp_spec = McpServerSpec(
                    name="corsi-mcp",
                    transport="stdio",
                    command=(sys.executable, "-m", "corsi.mcp"),
                    env={"PYTHONPATH": str(_WORKTREE_ROOT)},
                )
                session_id = await client.new_session(tmp_path, mcp_servers=[mcp_spec], timeout_sec=15.0)
                assert session_id.startswith("lite-")
                turn = await client.prompt(session_id, "List examples", timeout_sec=20.0)
                assert turn.stop_reason == "end_turn"
                assert "examples=" in turn.output_text
                assert turn.reported_usage == {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}
                assert "catalog_list_examples" in state.seen_tools
                assert state.seen_tool_results
                event_kinds = {ev.kind for ev in turn.events}
                assert {"thought", "tool_call", "tool_result", "message"}.issubset(event_kinds)
            finally:
                await client.close()

        asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.unit
def test_liteagent_truncate_history_never_orphans_tool_message():
    from corsi.harness.liteagent.core import _truncate_history

    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "t", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "r1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
    ]
    truncated = _truncate_history(messages, 4)
    assert truncated[0]["role"] == "system"
    assert truncated[1]["role"] != "tool"


@pytest.mark.unit
def test_liteagent_core_cancels_inflight_completion():
    class HangingCompletions:
        @staticmethod
        async def create(**_kwargs):
            await asyncio.sleep(30)

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=HangingCompletions()))
    core = LiteAgentCore(LiteAgentCoreConfig(model="mock"), client=fake_client)

    async def scenario():
        cancelled = asyncio.Event()

        async def trigger():
            await asyncio.sleep(0.05)
            cancelled.set()

        trig = asyncio.create_task(trigger())
        result = await asyncio.wait_for(
            core.run_turn([{"role": "user", "content": "hi"}], cancelled=cancelled),
            timeout=2.0,
        )
        await trig
        assert result.stop_reason == "cancelled"

    asyncio.run(scenario())


@pytest.mark.unit
@pytest.mark.parametrize("tools_enabled", [True, False])
def test_claude_runner_options_build_command_with_real_sdk(tools_enabled):
    claude_sdk = pytest.importorskip("claude_agent_sdk")
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

    opts = claude_sdk.ClaudeAgentOptions(
        cli_path="/bin/echo",
        tools=None if tools_enabled else [],
        allowed_tools=[],
        permission_mode="bypassPermissions" if tools_enabled else "dontAsk",
    )
    argv = SubprocessCLITransport(prompt="hi", options=opts)._build_command()
    assert "/bin/echo" in argv
    assert ("bypassPermissions" if tools_enabled else "dontAsk") in argv


@pytest.mark.unit
def test_default_liteagent_spawn_requests_write_permission():
    from corsi.application.interactive_host import default_liteagent_spawn_spec

    spec = default_liteagent_spawn_spec()
    assert "--ask-permission-for-writes" in spec.command
