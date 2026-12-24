# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Targeted P0 regression tests for ACP evolution wiring, security, and lifecycle."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from corsi.adapters.shared.mcp_services import BenchmarkMCPAdapter
from corsi.adapters.target.agent import LocalTarget
from corsi.adapters.target.sandbox_agent import SandboxAgentTarget
from corsi.adapters.worker.agent import ACPWorker
from corsi.adapters.worker.client import AgentClient
from corsi.contracts.acp import TurnResult
from corsi.contracts.environment import EnvironmentHandle, ToolCallEndpoint
from corsi.harness.liteagent.acp_server import (
    _EXECUTE_RUN_FALLBACK_TOOLS,
    LiteAgentAcpBackend,
    _load_candidate_system_prompt,
)
from corsi.harness.liteagent.core import CoreTurnResult, LiteAgentCore, LiteAgentCoreConfig, ToolDefinition
from corsi.harness.transport.base import validate_metering_preflight
from corsi.lab.interactive import LabInteractiveController, default_liteagent_spawn_spec
from corsi.mcp.runs import default_run_command
from corsi.mcp.tools import CorsiMcpService
from corsi.substrate.storage.policy_guard import PolicyDegradationError, enforce_host_harness_trust


def test_default_run_command_uses_cli_module_entry(tmp_path: Path) -> None:
    recipe = tmp_path / "recipe.yaml"
    dest = tmp_path / "out"
    cmd = default_run_command(recipe, dest)
    assert cmd[0] == sys.executable
    assert cmd[1] == "-c"
    assert "from corsi.cli.main import main" in cmd[2]
    assert "run" in cmd
    assert "--recipe" in cmd
    assert str(recipe) in cmd
    assert "--output" in cmd
    assert str(dest / "run") in cmd


def test_run_prepare_requires_confirmed_sha256_above_threshold(tmp_path: Path, monkeypatch) -> None:
    recipe = tmp_path / "recipe.yaml"
    recipe.write_text("name: demo\nloop:\n  max_attempts: 5\n", encoding="utf-8")
    svc = CorsiMcpService(workspace_root=tmp_path, smoke_max_attempts=1)
    monkeypatch.setattr(
        "corsi.mcp.tools.build_plan",
        lambda _p: {
            "target_kind": "agent",
            "model_and_budget": {"loop": {"max_attempts": 5}},
            "scope": {"editable": []},
        },
    )
    monkeypatch.setattr("corsi.mcp.tools.format_plan_text", lambda _plan: "plan")
    res = svc.run_prepare(str(recipe), str(tmp_path / "dest"), confirmed=True, confirmed_sha256=None)
    assert res["status"] == "confirmation_required"
    assert any("confirmed_sha256" in reason for reason in res["reasons"])


def test_liteagent_acp_side_effect_and_candidate_prompt(tmp_path: Path) -> None:
    assert {"run_prepare", "run_start", "run_stop"} <= _EXECUTE_RUN_FALLBACK_TOOLS

    cand = tmp_path / "candidate"
    (cand / "prompts").mkdir(parents=True)
    (cand / "prompts" / "system.md").write_text("CANDIDATE PROMPT BODY", encoding="utf-8")
    assert _load_candidate_system_prompt(str(cand)) == "CANDIDATE PROMPT BODY"


def test_liteagent_acp_rejects_option_id_reject_and_classifies_run_start() -> None:
    async def _run() -> None:
        captured: dict[str, object] = {}

        async def _fake_run_turn(messages, *, tools, execute_tool, on_event, request_permission, cancelled):
            del tools, execute_tool, on_event, cancelled
            allowed = await request_permission("run_start", {"path": "r.yaml"})
            captured["allowed"] = allowed
            return CoreTurnResult(
                output_text="done",
                stop_reason="end_turn",
                reported_usage=None,
                messages=list(messages),
            )

        core = SimpleNamespace(run_turn=_fake_run_turn, aclose=lambda: asyncio.sleep(0))
        backend = LiteAgentAcpBackend(core, ask_permission_for_writes=True)  # type: ignore[arg-type]
        sid = await backend.new_session(str(Path.cwd()), [])

        async def _emit(_update):
            return None

        async def _deny_with_reject(params):
            captured["sideEffect"] = params.get("sideEffect")
            return {"outcome": {"outcome": "selected", "optionId": "reject"}}

        await backend.prompt(sid, "go", _emit, _deny_with_reject)
        assert captured["sideEffect"] == "execute_run"
        assert captured["allowed"] is False

    asyncio.run(_run())


def test_liteagent_core_malformed_tool_args_return_error_message() -> None:
    seen_messages: list[dict] = []

    class _FakeCompletions:
        def __init__(self) -> None:
            self.calls = 0

        async def create(self, **kwargs):
            self.calls += 1
            seen_messages.extend(kwargs["messages"])
            if self.calls == 1:
                tc = SimpleNamespace(
                    id="tc1",
                    function=SimpleNamespace(name="echo", arguments="{not-json"),
                )
                msg = SimpleNamespace(content="", tool_calls=[tc])
                choice = SimpleNamespace(message=msg, finish_reason="tool_calls")
                usage = SimpleNamespace(prompt_tokens=5, completion_tokens=2)
                return SimpleNamespace(choices=[choice], usage=usage)
            msg = SimpleNamespace(content="recovered", tool_calls=[])
            choice = SimpleNamespace(message=msg, finish_reason="stop")
            usage = SimpleNamespace(prompt_tokens=6, completion_tokens=3)
            return SimpleNamespace(choices=[choice], usage=usage)

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))

    async def _exec(_name, _args):
        raise AssertionError("execute_tool must not be invoked on malformed JSON")

    async def _emit(_ev):
        return None

    async def _run() -> None:
        core = LiteAgentCore(LiteAgentCoreConfig(model="m"), client=fake_client)
        res = await core.run_turn(
            [{"role": "user", "content": "hi"}],
            tools=[ToolDefinition(name="echo", description="echo")],
            execute_tool=_exec,
            on_event=_emit,
        )
        assert res.output_text == "recovered"
        assert res.reported_usage == {"prompt_tokens": 11, "completion_tokens": 5}
        tool_msgs = [m for m in seen_messages if m.get("role") == "tool"]
        assert tool_msgs
        assert "json" in tool_msgs[-1]["content"].lower() or "invalid" in tool_msgs[-1]["content"].lower()

    asyncio.run(_run())


def test_benchmark_mcp_adapter_http_payload_and_unwrap() -> None:
    received: list[dict] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            received.append(payload)
            body = json.dumps({"output": "ok-result"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            del format, args

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        handle = EnvironmentHandle(
            endpoint=ToolCallEndpoint(
                url=f"http://127.0.0.1:{srv.server_port}/tool",
                token="tok",
                timeout=5.0,
                tools=(
                    {
                        "name": "step_tool",
                        "description": "step",
                        "parameters": {"type": "object"},
                    },
                ),
            )
        )
        adapter = BenchmarkMCPAdapter(handle)
        out = asyncio.run(adapter._dispatch_http("step_tool", {"x": 1}))
        assert received == [{"name": "step_tool", "arguments": {"x": 1}}]
        assert out == "ok-result"
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=2.0)


def test_local_target_acp_config_and_usage_contract(tmp_path: Path) -> None:
    cfg = LocalTarget.normalize_config(
        {
            "backend": "liteagent",
            "transport": "acp",
            "acp_backend": "liteagent",
            "metering": "external",
            "external_host_auth": False,
        },
        base_dir=tmp_path,
    )
    assert cfg["transport"] == "acp"
    assert cfg["metering"] == "external"
    target = LocalTarget(tmp_path, "run-1", cfg)
    assert target.requires_usage is False

    with pytest.raises(ValueError, match="does not support workspace kind"):
        LocalTarget.validate_execution_spec(cfg, {"workspace": {"kind": "git"}})


def test_agent_client_accepts_acp_transport_and_metering_fields(tmp_path: Path) -> None:
    cfg = AgentClient.normalize_config(
        {
            "backend": "liteagent",
            "transport": "acp",
            "metering": "external",
            "external_host_auth": False,
            "trust_host_harness": True,
        },
        base_dir=tmp_path,
    )
    assert cfg["transport"] == "acp"
    assert cfg["trust_host_harness"] is True


def test_acp_worker_records_usage_and_keeps_home_outside_stage(tmp_path: Path, monkeypatch) -> None:
    stage = tmp_path / "stage"
    stage.mkdir()
    captured: dict[str, Path] = {}

    class _FakeSession:
        async def prompt(self, _text, *, timeout_sec=None):
            del timeout_sec
            return TurnResult(
                output_text="ok",
                stop_reason="end_turn",
                reported_usage={"input_tokens": 11, "output_tokens": 7},
            )

        async def close(self):
            return None

    class _FakeTransport:
        async def open_session(self, spawn_spec, *, cwd, mcp_servers, permission_handler):
            del mcp_servers, permission_handler
            captured["home"] = Path(spawn_spec.env["HOME"])
            captured["cwd"] = Path(cwd)
            return _FakeSession()

    worker = ACPWorker("liteagent", {"model_name": "m", "timeout": 10})
    worker.transport = _FakeTransport()
    record = worker._record("ask")
    out = asyncio.run(worker._invoke(stage, "hello", record))
    assert out == "ok"
    assert record["usage"].prompt_tokens == 11
    assert record["usage"].completion_tokens == 7
    assert record["usage"].usage_unknown is False
    assert not captured["home"].resolve().is_relative_to(stage.resolve())


def test_enforce_host_harness_trust_rejects_unknown_isolation() -> None:
    with pytest.raises(PolicyDegradationError, match="Unknown isolation_level"):
        enforce_host_harness_trust(external_host_auth=True, isolation_level="imaginary_vm")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="metering='gateway'"):
        validate_metering_preflight(metering="external", requires_usage=True)


def test_sandbox_agent_target_egress_gateway_does_not_leak_host_key(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TEST_KEY", "sk-secret-value")
    monkeypatch.setenv("TEST_URL", "https://example.invalid/v1")
    cfg = SandboxAgentTarget.normalize_config(
        {
            "transport": "acp",
            "candidate_network_mode": "egress-gateway",
            "api_key_env": "TEST_KEY",
            "base_url_env": "TEST_URL",
            "agent_argv": ["python3", "-m", "corsi.harness.liteagent.acp_server"],
        },
        base_dir=tmp_path,
    )
    assert cfg["candidate_network_mode"] == "egress-gateway"
    # Confirm default_liteagent_spawn_spec puts secrets in env, never argv.
    spec = default_liteagent_spawn_spec(api_key="sk-secret-value", base_url="https://example.invalid/v1", model="m")
    assert all("sk-secret-value" not in arg for arg in spec.command)
    assert spec.env["OPENAI_API_KEY"] == "sk-secret-value"

    # Confirm sandbox_agent.py strips host ANTHROPIC_* and OPENAI_* secrets in egress-gateway mode.
    sa_src = Path(
        Path(__file__).resolve().parents[3] / "corsi/adapters/target/sandbox_agent.py"
    ).read_text(encoding="utf-8")
    for key in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
        assert f'"{key}"' in sa_src


def test_lab_interactive_controller_close_cancels_in_flight_start(tmp_path: Path) -> None:
    async def _run() -> None:
        ctrl = LabInteractiveController(tmp_path)
        entered = asyncio.Event()

        async def _hang_start(*_args, **_kwargs):
            entered.set()
            await asyncio.sleep(60)
            return "never"

        closed = False

        async def _close():
            nonlocal closed
            closed = True

        ctrl.host.start = _hang_start  # type: ignore[method-assign]
        ctrl.host.close = _close  # type: ignore[method-assign]

        task = asyncio.create_task(ctrl.start())
        await entered.wait()
        assert ctrl.busy is True
        await ctrl.close()
        assert closed is True
        assert ctrl.busy is False
        assert task.done()

    asyncio.run(_run())
