# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for C6 AgentWorker convergence, StageToolsMCP, scope registration, and decoupling."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from corsi.adapters.shared.mcp_services import StageToolsMCP
from corsi.adapters.worker.agent import ACPWorker, AgentWorker, EditTurnResult
from corsi.adapters.worker.agentic.benchmark_tools import ToolSession, serve, stage_tools_mcp_spec
from corsi.contracts.acp import SpawnSpec
from corsi.contracts.benchmark_tools import ToolContext, ToolResult, ToolSpec
from corsi.contracts.interfaces import DiagnoseOperator, OptimizeOperator, SelectOperator
from corsi.contracts.models import DiagnosisReport, OperatorContext, ScopeSpec, ScopeView
from corsi.harness.transport.command import CommandSession
from corsi.kernel.dispatch.worker_model import AgentClientAdapter
from corsi.orchestration.operator.diagnose.agentic_diagnoser import AgenticDiagnoser
from corsi.orchestration.operator.diagnose.artifact import ArtifactAgentDiagnoser
from corsi.orchestration.operator.diagnose.joint_artifact import JointArtifactAgentDiagnoser
from corsi.orchestration.operator.optimize.agentic_mutator import AgenticMutator
from corsi.orchestration.operator.select.agent_tree_selector import AgentTreeSelector
from corsi.substrate.acp.stdio import SubprocessStdioStream
from corsi.substrate.metering.external_usage import UsageStats

pytestmark = pytest.mark.unit


def test_cross_role_operators_do_not_inherit_optimize_operator():
    selector = AgentTreeSelector(count=2)
    assert isinstance(selector, SelectOperator)
    assert not isinstance(selector, OptimizeOperator)
    assert isinstance(AgenticMutator(), OptimizeOperator)


@pytest.mark.parametrize("cls", [AgenticDiagnoser, ArtifactAgentDiagnoser, JointArtifactAgentDiagnoser])
def test_diagnose_operators_do_not_inherit_optimize_operator(cls):
    op = cls()
    assert isinstance(op, DiagnoseOperator)
    assert not isinstance(op, OptimizeOperator)


def test_agent_client_adapter_edit_matches_invoke_contract(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(Path, "delete", Path.unlink, raising=False)
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "editable.py").write_bytes(b"x = 1\n")
    (ws / "readonly.txt").write_bytes(b"keep\n")
    seen: list[dict] = []

    class FakeInvokeClient:
        async def invoke(self, **kwargs):
            seen.append(kwargs)
            assert "workspace" not in kwargs
            assert kwargs["operation"] == "edit"
            assert kwargs["files"] == {"editable.py": b"x = 1\n", "readonly.txt": b"keep\n"}
            assert kwargs["editable"] == ["editable.py"]
            return {
                "error": None,
                "files": {"editable.py": b"x = 2\n", "readonly.txt": b"tampered\n"},
            }

    from corsi.substrate.storage.snapshot_store import ScopeViolation

    adapter = AgentClientAdapter(FakeInvokeClient())
    with pytest.raises(ScopeViolation, match="readonly.txt"):
        adapter.edit(
            ws,
            "bump x",
            scope=ScopeSpec(editable_globs=("editable.py",), readonly_globs=("readonly.txt",)),
        )
    assert len(seen) == 1
    assert (ws / "editable.py").read_bytes() == b"x = 1\n"
    assert (ws / "readonly.txt").read_bytes() == b"keep\n"

    class CleanInvokeClient:
        async def invoke(self, **kwargs):
            return {
                "error": None,
                "files": {"editable.py": b"x = 2\n", "readonly.txt": b"keep\n"},
            }

    result = AgentClientAdapter(CleanInvokeClient()).edit(
        ws,
        "bump x",
        scope=ScopeSpec(editable_globs=("editable.py",), readonly_globs=("readonly.txt",)),
    )
    assert result["error"] is None
    assert (ws / "editable.py").read_bytes() == b"x = 2\n"
    assert (ws / "readonly.txt").read_bytes() == b"keep\n"


def test_agent_client_adapter_edit_prefers_direct_edit_method(tmp_path: Path):
    calls = []

    class DirectWorker:
        def edit(self, ws_dir, instruction, *, scope=None):
            calls.append((ws_dir, instruction, scope))
            return "ok"

    assert AgentClientAdapter(DirectWorker()).edit(tmp_path, "do it") == "ok"
    assert calls == [(tmp_path, "do it", None)]


@pytest.mark.skipif(os.name != "posix", reason="POSIX process scopes required")
def test_acp_stdio_and_command_transport_register_outer_scope(tmp_path: Path, monkeypatch):
    scopes_dir = tmp_path / "scopes"
    scopes_dir.mkdir()
    monkeypatch.setenv("CORSI_EXECUTION_SCOPES", str(scopes_dir))

    async def _run():
        spec = SpawnSpec(command=(sys.executable, "-c", "import time; time.sleep(0.05)"))
        stream = await SubprocessStdioStream.spawn(spec, cwd=tmp_path)
        pid = stream.pid
        record = scopes_dir / str(pid)
        assert record.is_file()
        assert json.loads(record.read_text())["source"] == "acp-stdio"
        await stream.close()
        assert json.loads(record.read_text()).get("confirmed_empty") is True

        cmd_spec = SpawnSpec(command=(sys.executable, "-c", "print('hello')"))
        cmd_session = CommandSession("s1", cmd_spec, tmp_path)
        turn = await cmd_session.prompt("")
        assert "hello" in turn.output_text
        cmd_records = [
            json.loads(p.read_text()) for p in scopes_dir.iterdir() if p.name.isdigit() and int(p.name) != pid
        ]
        assert len(cmd_records) == 1
        assert cmd_records[0]["source"] == "command-transport"
        assert cmd_records[0].get("confirmed_empty") is True

    asyncio.run(_run())


@pytest.mark.skipif(os.name != "posix", reason="POSIX Unix socket required")
def test_stage_tools_mcp_serves_benchmark_tool_and_checkpoint(tmp_path: Path):
    records = []
    tool = SimpleNamespace(
        spec=ToolSpec("ping", "Ping tool", {"type": "object", "properties": {}}, {"type": "object"}),
        invoke=lambda arguments, *, context: ToolResult("ok", {"pong": context.call_id}),
    )
    context = ToolContext(
        "c6-call",
        tmp_path,
        time.monotonic() + 20,
        lambda name, value: records.append((name, value)),
        None,
        {},
        tmp_path,
        4096,
    )
    session = ToolSession({"ping": tool}, ["ping"], context)
    with serve(session, process_group=os.getpgrp) as endpoint:
        spec = stage_tools_mcp_spec(endpoint)
        assert spec.transport == "stdio"
        assert "corsi.adapters.shared.mcp_services" in spec.command
        adapter = StageToolsMCP(endpoint)

        async def _check():
            init = await adapter.handle_jsonrpc(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}
            )
            assert init["result"]["serverInfo"]["name"] == "corsi_stage"
            listed = await adapter.handle_jsonrpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            assert [t["name"] for t in listed["result"]["tools"]] == ["benchmark_ping"]
            called = await adapter.handle_jsonrpc(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "benchmark_ping", "arguments": {}},
                }
            )
            assert json.loads(called["result"]["content"][0]["text"]) == {"pong": "c6-call"}

        asyncio.run(_check())


def test_acp_worker_workswarm_alias_and_edit_staged_options():
    worker = AgentWorker.for_backend(
        "workswarm",
        {"timeout": 30},
        transport="acp",
        session_mode="continuous",
    )
    assert isinstance(worker, ACPWorker)
    assert worker.name == "workswarm"
    assert worker.backend_key == "jiuwenswarm"
    assert worker.session_mode == "continuous"


def test_agent_workspace_runner_routes_to_ctx_agent_edit_staged():
    seen = {}

    class FakeWorker:
        def edit_staged(self, workspace, prompt, *, state_dir=None, mcp_servers=(), timeout_sec=None):
            seen["workspace"] = Path(workspace)
            seen["state_dir"] = Path(state_dir)
            seen["mcp_servers"] = mcp_servers
            seen["timeout_sec"] = timeout_sec
            (Path(workspace) / "main.py").write_bytes(b"print('upgraded')\n")
            return EditTurnResult(
                output_text="done",
                stop_reason="end_turn",
                usage=UsageStats(llm_calls=1, prompt_tokens=10, completion_tokens=5, total_tokens=15),
                native_session_id="sess-1",
            )

    class MemCandidate:
        parent_id = "p0"

        def __init__(self):
            self.files = {"main.py": b"print('old')\n"}

        def list_paths(self):
            return tuple(self.files)

        def read_bytes(self, path):
            return self.files[path]

        def access(self, path):
            return "editable"

        def write_bytes(self, path, content):
            self.files[path] = content

        def delete(self, path):
            del self.files[path]

    records = {}
    cand = MemCandidate()
    ctx = OperatorContext(call_id="c6-route", agent=FakeWorker(), record=records.__setitem__)
    AgenticMutator().optimize(cand, DiagnosisReport("p0", "upgrade"), ctx)
    assert cand.files["main.py"] == b"print('upgraded')\n"
    assert seen["timeout_sec"] == 1200
    assert records["agentic-session"]["transport"] == "acp"
    assert records["agentic-session"]["native_session_id"] == "sess-1"
    assert records["native-usage"]["total_tokens"] == 15


def test_agentic_diagnoser_forwards_ctx_agent_to_runner():
    seen = {}

    class FakeWorker:
        def edit_staged(self, workspace, prompt, *, state_dir=None, mcp_servers=(), timeout_sec=None):
            seen["called"] = True
            (Path(workspace) / ".diagnosis" / "REPORT.md").write_text("root cause found", encoding="utf-8")
            return EditTurnResult(
                output_text="diagnosed",
                stop_reason="end_turn",
                usage=UsageStats(usage_unknown=True),
            )

    parent = ScopeView("p0", {"main.py": b"x = 1\n"})
    ctx = OperatorContext(call_id="diag-1", agent=FakeWorker(), record=lambda *_: None)
    report = AgenticDiagnoser().diagnose(parent, {"split": "train", "snapshot_id": "p0"}, ctx)
    assert seen["called"] is True
    assert report.summary == "root cause found"
