# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Convergence verification tests for PR 3: zero-openjiuwen LiteAgent, LocalTarget ACP, and no wheel build."""

from __future__ import annotations

import asyncio
import importlib
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from corsi.adapters.target.agent import LocalTarget
from corsi.harness.liteagent import materialize

_WORKTREE_ROOT = Path(__file__).resolve().parents[3]

_SIMPLE_ACP_SERVER = """
import asyncio
from corsi.substrate.acp import ACPServer

class Backend:
    async def new_session(self, cwd, mcp_servers):
        return "sess-local-acp"

    async def prompt(self, session_id, text, emit_update, request_permission):
        await emit_update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "LOCAL_ACP:" + text}})
        return {"stopReason": "end_turn"}

    async def cancel(self, session_id):
        return None

asyncio.run(ACPServer(Backend(), agent_capabilities={"loadSession": False}).serve())
"""


@pytest.mark.unit
def test_core_and_liteagent_import_cleanly_without_openjiuwen():
    # Run in a fresh interpreter with openjiuwen forcefully blocked via sys.meta_path / sys.modules.
    code = """
import importlib, sys
sys.modules["openjiuwen"] = None
sys.modules["openjiuwen.core"] = None
modules = [
    "corsi.harness.liteagent",
    "corsi.harness.liteagent.sdk",
    "corsi.harness.liteagent.runner",
    "corsi.harness.liteagent.resources.runtime.rail_base",
    "corsi.harness.liteagent.resources.runtime.workspace",
    "corsi.harness.liteagent.resources.runtime.agent",
    "corsi.harness.liteagent.resources.rails.skills",
    "corsi.harness.liteagent.resources.rails.subagents",
    "corsi.harness.liteagent.resources.rails.jev_gate",
    "corsi.adapters.worker.liteagent",
    "corsi.adapters.target.agent",
    "corsi.mcp",
    "corsi.lab.server",
    "corsi.cli.main",
    "corsi.substrate.metering.model_client",
    "corsi.substrate.telemetry.runtime_logging",
]
for name in modules:
    importlib.import_module(name)
print("ZERO_OPENJIUWEN_IMPORTS_OK")
"""
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(_WORKTREE_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        env={"PYTHONPATH": str(_WORKTREE_ROOT), "PATH": "/usr/bin:/bin"},
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "ZERO_OPENJIUWEN_IMPORTS_OK" in proc.stdout


@pytest.mark.unit
def test_liteagent_runtime_executes_skills_and_rails_without_openjiuwen(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "openjiuwen", None)
    agent_mod = importlib.import_module("corsi.harness.liteagent.resources.runtime.agent")
    rail_base = importlib.import_module("corsi.harness.liteagent.resources.runtime.rail_base")

    workspace_dir = materialize(tmp_path / "cand")
    skill_dir = workspace_dir / "skills" / "greet"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: greet\ndescription: Return a concise greeting.\n---\nSay hello warmly.\n",
        encoding="utf-8",
    )
    agent_yaml = (workspace_dir / "agent.yaml").read_text(encoding="utf-8")
    (workspace_dir / "agent.yaml").write_text(
        agent_yaml.replace("skills: []", "skills: [greet]"),
        encoding="utf-8",
    )

    calls = {"count": 0}

    async def fake_model(_messages, *, tools=None):
        calls["count"] += 1
        if calls["count"] == 1:
            assert tools and any(t["function"]["name"] == "read_skill" for t in tools)
            return rail_base.AssistantResponse(
                content="",
                tool_calls=[rail_base.ToolCall(id="c1", name="read_skill", arguments='{"skill": "greet"}')],
            )
        return rail_base.AssistantResponse(content="Hello from zero-openjiuwen LiteAgent!")

    monkeypatch.setattr(agent_mod, "model_call", lambda _cfg: fake_model)
    events = []
    work = tmp_path / "work"
    work.mkdir()
    result = asyncio.run(
        agent_mod.run(
            "Say hi",
            workspace_dir=str(workspace_dir),
            emit=events.append,
            max_turns=4,
            working_dir=str(work),
            llm_config={"base_url": "http://127.0.0.1:9/v1", "api_key": "k", "model_name": "m"},
            web_config={},
        )
    )
    assert result["stop_reason"] == "completed"
    assert result["answer"] == "Hello from zero-openjiuwen LiteAgent!"
    assert any(
        ev.get("kind") == "tool_call"
        and ev.get("tool") == "read_skill"
        and "Say hello warmly." in str(ev.get("result", ""))
        for ev in events
    )


@pytest.mark.unit
def test_local_target_acp_transport_dispatches_and_reports_honest_usage(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(_WORKTREE_ROOT))
    secret = "sk-local-acp-secret-12345"
    monkeypatch.setenv("TEST_ACP_API_KEY", secret)
    echo_server = (
        "import asyncio, os\n"
        "from corsi.substrate.acp import ACPServer\n"
        "class Backend:\n"
        "    async def new_session(self, cwd, mcp_servers):\n"
        "        return 'sess-local-acp'\n"
        "    async def prompt(self, session_id, text, emit_update, request_permission):\n"
        "        key = os.environ.get('OPENAI_API_KEY', '')\n"
        "        await emit_update({'sessionUpdate': 'agent_message_chunk', "
        "'content': {'type': 'text', 'text': 'LOCAL_ACP:' + text + ' ' + key}})\n"
        "        return {'stopReason': 'end_turn'}\n"
        "    async def cancel(self, session_id):\n"
        "        return None\n"
        "asyncio.run(ACPServer(Backend(), agent_capabilities={'loadSession': False}).serve())\n"
    )
    cfg = LocalTarget.normalize_config(
        {
            "backend": "liteagent",
            "transport": "acp",
            "acp_backend": "custom",
            "api_key_env": "TEST_ACP_API_KEY",
            "acp_command": [sys.executable, "-u", "-c", echo_server],
        },
        base_dir=tmp_path,
    )
    target = LocalTarget(tmp_path, "run-local-acp", cfg)
    task = SimpleNamespace(
        task_id="t1",
        content_id="c1",
        repetition=0,
        public_input={"prompt": "ping-acp"},
    )
    res = target.execute("snap-1", task, timeout=15.0)
    assert res["status"] == "completed"
    assert res["answer"] == "LOCAL_ACP:ping-acp [REDACTED]"
    assert res["output"]["answer"] == "LOCAL_ACP:ping-acp [REDACTED]"
    assert secret not in str(res["output"]["events"])
    assert res["output"]["usage_unknown"] is True
    assert res["token_usage"]["complete"] is False
    assert res["token_usage"]["usage_unknown"] is True


@pytest.mark.unit
def test_local_target_acp_rejects_container_image_and_error_stop_reason(tmp_path, monkeypatch):
    from corsi.contracts.benchmark import AdapterError

    with pytest.raises(ValueError, match="host-only"):
        LocalTarget.normalize_config(
            {
                "backend": "liteagent",
                "transport": "acp",
                "container_image": "example/agent:latest",
                "acp_command": [sys.executable, "-u", "-c", _SIMPLE_ACP_SERVER],
            },
            base_dir=tmp_path,
        )

    monkeypatch.setenv("PYTHONPATH", str(_WORKTREE_ROOT))
    err_server = _SIMPLE_ACP_SERVER.replace("'end_turn'", "'error'").replace('"end_turn"', '"error"')
    cfg = LocalTarget.normalize_config(
        {
            "backend": "liteagent",
            "transport": "acp",
            "acp_backend": "custom",
            "acp_command": [sys.executable, "-u", "-c", err_server],
        },
        base_dir=tmp_path,
    )
    target = LocalTarget(tmp_path, "run-local-acp-err", cfg)
    task = SimpleNamespace(
        task_id="t1",
        content_id="c1",
        repetition=0,
        public_input={"prompt": "fail-me"},
    )
    with pytest.raises(AdapterError, match="stop_reason='error'") as exc_info:
        target.execute("snap-1", task, timeout=15.0)
    assert exc_info.value.facts["status"] == "failed"
    assert exc_info.value.facts["token_usage"]["complete"] is False


@pytest.mark.unit
def test_local_target_acp_materializes_snapshot_and_sets_candidate_dir(tmp_path, monkeypatch):
    from corsi.substrate.storage.snapshot_store import FileRules, FileState, SnapshotStore, build_snapshot

    monkeypatch.setenv("PYTHONPATH", str(_WORKTREE_ROOT))
    store = SnapshotStore(tmp_path, FileRules(lambda _: True, "agent-snapshot"))
    snap = store.save(build_snapshot({"marker.txt": FileState(b"SNAP_SENTINEL_42")}))
    snap_server = (
        "import asyncio, os\n"
        "from pathlib import Path\n"
        "from corsi.substrate.acp import ACPServer\n"
        "class Backend:\n"
        "    async def new_session(self, cwd, mcp_servers):\n"
        "        return 'sess-snap'\n"
        "    async def prompt(self, session_id, text, emit_update, request_permission):\n"
        "        cand = Path(os.environ['CORSI_CANDIDATE_DIR'])\n"
        "        marker = (cand / 'marker.txt').read_text(encoding='utf-8')\n"
        "        await emit_update({'sessionUpdate': 'agent_message_chunk', "
        "'content': {'type': 'text', 'text': 'CAND:' + marker}})\n"
        "        return {'stopReason': 'end_turn'}\n"
        "    async def cancel(self, session_id):\n"
        "        return None\n"
        "asyncio.run(ACPServer(Backend(), agent_capabilities={'loadSession': False}).serve())\n"
    )
    cfg = LocalTarget.normalize_config(
        {
            "backend": "liteagent",
            "transport": "acp",
            "acp_backend": "custom",
            "acp_command": [sys.executable, "-u", "-c", snap_server],
        },
        base_dir=tmp_path,
    )
    target = LocalTarget(tmp_path, "run-local-acp-snap", cfg)
    task = SimpleNamespace(
        task_id="t1",
        content_id="c1",
        repetition=0,
        public_input={"prompt": "check"},
    )
    res = target.execute(snap.snapshot_id, task, timeout=15.0)
    assert res["status"] == "completed"
    assert res["answer"] == "CAND:SNAP_SENTINEL_42"


@pytest.mark.unit
def test_local_target_acp_rejects_container_image_and_git_workspace(tmp_path):
    with pytest.raises(ValueError, match="host-only"):
        LocalTarget.normalize_config(
            {"backend": "liteagent", "container_image": "python:3.12-slim"},
            base_dir=tmp_path,
        )
    cfg = LocalTarget.normalize_config(
        {"backend": "liteagent", "transport": "acp", "acp_backend": "custom"},
        base_dir=tmp_path,
    )
    with pytest.raises(ValueError, match="does not support workspace kind 'git'"):
        LocalTarget.validate_execution_spec(cfg, {"workspace": {"kind": "git"}})
    native_cfg = LocalTarget.normalize_config({"backend": "liteagent"}, base_dir=tmp_path)
    with pytest.raises(ValueError, match="does not support workspace kind 'git'"):
        LocalTarget.validate_execution_spec(native_cfg, {"workspace": {"kind": "git"}})


@pytest.mark.unit
def test_local_target_acp_attaches_host_interactive_env_mcp_bridge(tmp_path, monkeypatch):
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from corsi.contracts.environment import EnvironmentHandle, ToolCallEndpoint

    secret_token = "tok-secret-9876"
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            auth = self.headers.get("Authorization")
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            received.append({"auth": auth, "body": body})
            resp = json.dumps({"output": "PONG:" + str(body.get("arguments", {}).get("msg", ""))}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, format, *args):
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("PYTHONPATH", str(_WORKTREE_ROOT))
        mcp_acp_server = (
            "import asyncio, json\n"
            "from corsi.substrate.acp import ACPServer\n"
            "class Backend:\n"
            "    def __init__(self):\n"
            "        self.servers = []\n"
            "    async def new_session(self, cwd, mcp_servers):\n"
            "        self.servers = mcp_servers\n"
            "        return 'sess-mcp'\n"
            "    async def prompt(self, session_id, text, emit_update, request_permission):\n"
            "        srv = self.servers[0]\n"
            "        env = {item['name']: item['value'] for item in srv.get('env', [])}\n"
            "        proc = await asyncio.create_subprocess_exec(\n"
            "            srv['command'],\n"
            "            *srv.get('args', []),\n"
            "            env=env,\n"
            "            stdin=asyncio.subprocess.PIPE,\n"
            "            stdout=asyncio.subprocess.PIPE,\n"
            "        )\n"
            "        async def rpc(req):\n"
            "            proc.stdin.write((json.dumps(req) + '\\n').encode('utf-8'))\n"
            "            await proc.stdin.drain()\n"
            "            return json.loads((await proc.stdout.readline()).decode('utf-8'))\n"
            "        await rpc({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}})\n"
            "        listed = await rpc({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list', 'params': {}})\n"
            "        res = await rpc({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', "
            "'params': {'name': 'ping', 'arguments': {'msg': 'hello'}}})\n"
            "        proc.stdin.close()\n"
            "        await proc.wait()\n"
            "        reply = listed['result']['tools'][0]['name'] + '=' + res['result']['content'][0]['text']\n"
            "        await emit_update({'sessionUpdate': 'agent_message_chunk', "
            "'content': {'type': 'text', 'text': reply}})\n"
            "        return {'stopReason': 'end_turn'}\n"
            "    async def cancel(self, session_id):\n"
            "        return None\n"
            "asyncio.run(ACPServer(Backend(), agent_capabilities={'loadSession': False}).serve())\n"
        )
        cfg = LocalTarget.normalize_config(
            {
                "backend": "liteagent",
                "transport": "acp",
                "acp_backend": "custom",
                "acp_command": [sys.executable, "-u", "-c", mcp_acp_server],
            },
            base_dir=tmp_path,
        )
        target = LocalTarget(tmp_path, "run-local-acp-env", cfg)
        task = SimpleNamespace(
            task_id="t1",
            content_id="c1",
            repetition=0,
            public_input={"prompt": "ping"},
            environment_handle=EnvironmentHandle(
                endpoint=ToolCallEndpoint(
                    url=f"http://127.0.0.1:{port}/call",
                    token=secret_token,
                    tools=({"name": "ping", "description": "Ping environment", "parameters": {"type": "object"}},),
                    timeout=5.0,
                ),
                prompt_addon="Use ping tool",
            ),
        )
        res = target.execute("snap-1", task, timeout=15.0)
        assert res["status"] == "completed"
        assert res["answer"] == "ping=PONG:hello"
        assert secret_token not in json.dumps(res)
        assert received == [{"auth": f"Bearer {secret_token}", "body": {"name": "ping", "arguments": {"msg": "hello"}}}]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


@pytest.mark.unit
def test_local_target_acp_runs_interactive_env_lifecycle(tmp_path, monkeypatch):
    import hashlib
    import json

    from corsi.contracts.environment import EnvironmentHandle, InteractiveEnvironment, ToolCallEndpoint
    from corsi.substrate.storage.archive import Archive

    events = []

    class _FakeEnv(InteractiveEnvironment):
        @classmethod
        def from_execution(cls, config, *, directory, run_id):
            del config
            return cls(directory, run_id)

        def __init__(self, directory, run_id):
            self.directory = Path(directory)
            self.run_id = run_id

        async def start(self, task, workspace, *, snapshot_id, working_dir, deadline):
            del task, workspace, snapshot_id, working_dir, deadline
            events.append("start")
            return EnvironmentHandle(
                endpoint=ToolCallEndpoint(
                    url="http://127.0.0.1:1/call",
                    token="env-tok-secret",
                    tools=({"name": "ping", "description": "Ping", "parameters": {"type": "object"}},),
                    timeout=5.0,
                ),
                prompt_addon="ENV-ADDON",
            )

        async def finish(self, task, *, snapshot_id, archive_dir, deadline):
            del task, snapshot_id, deadline
            events.append("finish")
            archive = Archive(Path(archive_dir), self.run_id)
            return archive.write_json_artifact("env-state.json", {"ok": True})

        async def close(self):
            events.append("close")

    monkeypatch.setattr(sys.modules[__name__], "_FakeEnv", _FakeEnv, raising=False)
    monkeypatch.setenv("PYTHONPATH", str(_WORKTREE_ROOT))
    conditions = {
        "workspace": {"kind": "interactive_env", "provider": f"{__name__}:_FakeEnv", "config": {}},
        "result": {"kind": "env_artifacts", "artifact_name": "fake_state"},
    }
    target = LocalTarget.from_runtime(
        {
            "backend": "liteagent",
            "transport": "acp",
            "acp_backend": "custom",
            "acp_command": [sys.executable, "-u", "-c", _SIMPLE_ACP_SERVER],
        },
        {"directory": tmp_path, "run_id": "run-env-lifecycle", "conditions": conditions},
    )
    task = SimpleNamespace(
        task_id="t1",
        content_id="c1",
        repetition=0,
        public_input={"prompt": "go"},
        execution_input={"environment": {"seed": 1}},
    )
    res = target.execute("snap-1", task, timeout=15.0)
    assert events == ["start", "finish", "close"]
    assert res["status"] == "completed"
    assert "answer" not in res
    art = res["result_artifacts"]["fake_state"]
    assert art in res["artifacts"]
    raw = (tmp_path / art["path"]).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == art["sha256"]
    assert json.loads(raw) == {"ok": True}
    assert "env-tok-secret" not in json.dumps(res)


@pytest.mark.unit
def test_container_dockerfile_does_not_build_corsi_wheel():
    dockerfile = (_WORKTREE_ROOT / "corsi/substrate/container/runtime/Dockerfile").read_text(encoding="utf-8")
    assert "uv build --wheel" not in dockerfile
    assert "corsi-*.whl" not in dockerfile
    assert "--no-build-isolation" not in dockerfile
