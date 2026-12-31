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
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "t", "arguments": "{}"}}],
        },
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
    mode = "bypassPermissions" if tools_enabled else "dontAsk"
    if "--permission-mode" in argv:
        assert argv[argv.index("--permission-mode") + 1] == mode
    else:
        assert f"--permission-mode={mode}" in argv


@pytest.mark.unit
def test_default_liteagent_spawn_requests_write_permission():
    from corsi.application.interactive_host import default_liteagent_spawn_spec

    spec = default_liteagent_spawn_spec()
    assert "--ask-permission-for-writes" in spec.command


@pytest.mark.unit
@pytest.mark.parametrize("reject_stream", [False, True])
def test_liteagent_streams_text_once_and_keeps_usage(reject_stream):
    from tests.support.replay import chat_json_response, chat_sse_frame, dynamic_replay_server

    usage = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
    requests = []
    parts = []

    def respond(req):
        requests.append(req.body.get("stream", False))
        if reject_stream and requests[-1]:
            return {"status": 400, "body_json": {"error": {"message": "stream not supported"}}}
        if not requests[-1]:
            message = {"role": "assistant", "content": "评估中"}
            return {"status": 200, "body_json": chat_json_response(message=message, finish_reason="stop", usage=usage)}
        return {
            "status": 200,
            "headers": {"content-type": "text/event-stream"},
            "sse_chunks": [
                chat_sse_frame(delta={"role": "assistant", "content": "评估"}),
                chat_sse_frame(delta={"content": "中"}),
                chat_sse_frame(delta={}, finish_reason="stop", usage=usage),
                "data: [DONE]\n\n",
            ],
        }

    async def emit(event):
        parts.append(event["content"]["text"])

    async def scenario(url):
        config = LiteAgentCoreConfig(model="local-test", base_url=url, api_key="test", stream=True)
        core = LiteAgentCore(config)
        try:
            return await core.run_turn([{"role": "user", "content": "当前阶段"}], on_event=emit)
        finally:
            await core.aclose()

    with dynamic_replay_server(respond, protocol="chat") as server:
        result = asyncio.run(scenario(server.base_url))
    assert requests == ([True, False] if reject_stream else [True])
    assert parts == (["评估中"] if reject_stream else ["评估", "中"])
    assert result.output_text == "评估中"
    assert result.reported_usage == usage


def test_lab_loads_a_transcript_in_a_fresh_liteagent_subprocess(tmp_path):
    from corsi.application.interactive_host import InteractiveHost, default_liteagent_spawn_spec
    from tests.support.replay import chat_json_response, dynamic_replay_server

    seen = []

    def respond(request):
        seen.extend(request.body["messages"])
        result = chat_json_response(message={"role": "assistant", "content": "已恢复"})
        return {"status": 200, "body_json": result}

    async def scenario(url):
        task = "lite-" + "b" * 32
        history = [{"role": "user", "content": "运行一轮"}, {"role": "assistant", "content": "等待确认"}]
        host = InteractiveHost()
        spec = default_liteagent_spawn_spec(
            extra_args=("--model", "test", "--base-url", url, "--api-key", "local", "--allow-history-load"),
            env={"PYTHONPATH": str(_WORKTREE_ROOT), "NO_PROXY": "127.0.0.1,localhost"},
        )
        try:
            loaded = await host.start(spec, cwd=tmp_path, inject_corsi_mcp=False, resume=(task, history))
            assert loaded == task
            turn, _, _ = await host.send_message("继续")
            assert turn.output_text == "已恢复"
            assert seen[1:] == [*history, {"role": "user", "content": "继续"}]
        finally:
            await host.close()

    with dynamic_replay_server(respond, protocol="chat") as server:
        asyncio.run(scenario(server.base_url))


@pytest.mark.parametrize("tool", ["propose_control", "run_stop"])
def test_control_receipt_ends_turn_before_another_tool_or_completion(tool):
    from tests.support.replay import chat_json_response, dynamic_replay_server

    calls = []

    def respond(_request):
        calls.append("model")
        tool_calls = [
            {"id": str(index), "type": "function", "function": {"name": name, "arguments": "{}"}}
            for index, name in enumerate((tool, "unexpected"))
        ]
        result = chat_json_response(message={"role": "assistant", "tool_calls": tool_calls}, finish_reason="tool_calls")
        return {"status": 200, "body_json": result}

    async def execute(name, _args):
        calls.append(name)
        return json.dumps({"pending_confirmation": "stop", "executed": False})

    async def scenario(url):
        core = LiteAgentCore(LiteAgentCoreConfig(model="test", base_url=url, api_key="test"))
        try:
            return await core.run_turn(
                [{"role": "user", "content": "请停止"}],
                tools=[ToolDefinition(tool, "提议")],
                execute_tool=execute,
            )
        finally:
            await core.aclose()

    with dynamic_replay_server(respond, protocol="chat") as server:
        turn = asyncio.run(scenario(server.base_url))
    assert turn.stop_reason == "end_turn" and "尚未执行" in turn.output_text
    assert calls == ["model", tool]
    assert len(turn.messages[-3]["tool_calls"]) == 1


def test_liteagent_submits_external_mcp_proposal_without_inline_approval(tmp_path, monkeypatch):
    from corsi.application.assistant_store import AssistantStore
    from corsi.application.interactive_host import InteractiveHost, default_liteagent_spawn_spec
    from tests.support.replay import chat_json_response, dynamic_replay_server

    monkeypatch.setenv("CORSI_HOME", str(tmp_path / "private"))
    project = tmp_path / "project"
    project.mkdir()
    (project / "recipe.yaml").write_bytes((_WORKTREE_ROOT / "examples/hello_world/recipe.yaml").read_bytes())
    requests = []

    def respond(request):
        requests.append(request.body["messages"])
        arguments = json.dumps(dict(path="recipe.yaml", destination="from-chat"))
        call = dict(id="proposal", type="function", function=dict(name="run_start", arguments=arguments))
        response = chat_json_response(message=dict(role="assistant", tool_calls=[call]), finish_reason="tool_calls")
        return dict(status=200, body_json=response)

    async def scenario(url):
        host = InteractiveHost()
        spec = default_liteagent_spawn_spec(
            extra_args=("--model", "test", "--base-url", url, "--api-key", "local", "--max-turns", "2"),
            env={"PYTHONPATH": str(_WORKTREE_ROOT), "NO_PROXY": "127.0.0.1,localhost"},
        )
        try:
            await host.start(spec, cwd=project)
            turn, _, _ = await host.send_message("申请启动")
            assert turn.stop_reason == "end_turn" and "尚未执行" in turn.output_text
        finally:
            await host.close()

    with dynamic_replay_server(respond, protocol="chat") as server:
        asyncio.run(scenario(server.base_url))
    assert len(requests) == 1 and not (project / "local_runs/from-chat").exists()
    store = AssistantStore(project)
    (thread,) = store.threads()
    assert store.latest_proposal(thread["thread_id"])["status"] == "pending"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("status", "message"),
    [
        (400, "Unsupported parameter: include_usage"),
        (422, "Unprocessable entity"),
        (501, "Not implemented"),
    ],
)
def test_liteagent_stream_fallback_on_status_without_stream_keyword(status, message):
    from tests.support.replay import chat_json_response, dynamic_replay_server

    usage = {"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7}
    requests = []
    events = []

    def respond(req):
        requests.append(req.body.get("stream", False))
        if requests[-1]:
            return {"status": status, "body_json": {"error": {"message": message}}}
        return {
            "status": 200,
            "body_json": chat_json_response(
                message={"role": "assistant", "content": "已回退"},
                finish_reason="stop",
                usage=usage,
            ),
        }

    async def emit(event):
        events.append(event)

    async def scenario(url):
        core = LiteAgentCore(LiteAgentCoreConfig(model="local-test", base_url=url, api_key="test", stream=True))
        try:
            return await core.run_turn([{"role": "user", "content": "hi"}], on_event=emit)
        finally:
            await core.aclose()

    with dynamic_replay_server(respond, protocol="chat") as server:
        result = asyncio.run(scenario(server.base_url))
    # AsyncOpenAI retries 5xx by default (max_retries=2) before raising APIStatusError(501).
    if status == 501:
        assert requests[-1] is False and len(requests) >= 2 and all(requests[:-1])
    else:
        assert requests == [True, False]
    assert result.output_text == "已回退"
    assert result.reported_usage == usage
    assert events == [{"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "已回退"}}]


@pytest.mark.unit
@pytest.mark.parametrize(("with_tool_call", "expected_kind"), [(False, "agent_message_chunk"), (True, "thought")])
def test_liteagent_stream_emits_final_content_when_no_deltas(with_tool_call, expected_kind):
    class NoDeltaStream:
        def __init__(self, response):
            self._response = response

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

        async def get_final_completion(self):
            return self._response

    tool_calls = (
        [SimpleNamespace(id="c1", function=SimpleNamespace(name="noop", arguments="{}"))] if with_tool_call else []
    )
    responses = [
        SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="最终内容", tool_calls=tool_calls))],
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2),
        ),
        SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="done", tool_calls=[]))],
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2),
        ),
    ]
    idx = {"n": 0}

    class FakeCompletions:
        @staticmethod
        def stream(**_kwargs):
            resp = responses[idx["n"]]
            idx["n"] += 1
            return NoDeltaStream(resp)

    events = []

    async def emit(event):
        events.append(event)

    async def execute(_name, _args):
        return "{}"

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
    core = LiteAgentCore(LiteAgentCoreConfig(model="mock", stream=True), client=fake_client)
    result = asyncio.run(
        core.run_turn(
            [{"role": "user", "content": "hi"}],
            tools=(ToolDefinition(name="noop", description="no-op"),) if with_tool_call else (),
            execute_tool=execute if with_tool_call else None,
            on_event=emit,
        )
    )
    assert events[0] == {"sessionUpdate": expected_kind, "content": {"type": "text", "text": "最终内容"}}
    assert result.stop_reason == "end_turn"


@pytest.mark.unit
def test_liteagent_load_session_without_history_raises_value_error(tmp_path):
    from corsi.harness.liteagent.acp_server import LiteAgentAcpBackend

    core = LiteAgentCore(LiteAgentCoreConfig(model="mock"), client=object())
    backend = LiteAgentAcpBackend(core)
    with pytest.raises(ValueError, match="Expected a bounded transcript"):
        asyncio.run(backend.load_session("lite-" + "a" * 16, str(tmp_path), []))
