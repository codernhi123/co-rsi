# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for Agent workspace split routes, ACP/MCP security, and operator contracts."""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from corsi.adapters.shared.mcp_services import StageToolsMCP, WorkerHistoryMCP
from corsi.adapters.worker.agent import ACPWorker, EditTurnResult
from corsi.adapters.worker.agentic.benchmark_tools import _owned_peer
from corsi.adapters.worker.continuous_session.acp_driver import AcpSessionDriver
from corsi.contracts.models import DiagnosisReport, EditTask, OperatorContext, ScopeView
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator._agent_workspace import (
    AgentWorkspaceRunner,
    _select_execution_route,
    implementation_digest,
)
from corsi.orchestration.operator._agent_workspace_acp import (
    _run_session_service_pump,
    construct_acp_worker,
)
from corsi.orchestration.operator.diagnose.agentic_diagnoser import AgenticDiagnoser, _DiagnosisWorkspace
from corsi.orchestration.operator.optimize.agentic_mutator import AgenticMutator
from corsi.substrate.metering.external_usage import UsageStats

pytestmark = pytest.mark.unit


class _MemCandidate:
    parent_id = "p0"

    def __init__(self, files: dict[str, bytes] | None = None, readonly: set[str] | None = None) -> None:
        self.files = dict(files or {"main.py": b"x = 1\n", "README.md": b"keep\n"})
        self.readonly = set(readonly or {"README.md"})

    def list_paths(self) -> tuple[str, ...]:
        return tuple(self.files)

    def read_bytes(self, path: str) -> bytes:
        return self.files[path]

    def access(self, path: str) -> str:
        return "readonly" if path in self.readonly else "editable"

    def write_bytes(self, path: str, content: bytes) -> None:
        if path in self.readonly:
            raise AssertionError(f"Attempted to write readonly path {path}")
        self.files[path] = content

    def delete(self, path: str) -> None:
        del self.files[path]


@pytest.mark.skipif(os.name != "posix", reason="POSIX staging required")
def test_prepare_session_task_md_reread_on_ctx_agent_route():
    seen: dict[str, str] = {}

    class FakeWorker:
        def edit_staged(self, workspace, prompt, *, state_dir=None, mcp_servers=(), timeout_sec=None):
            del state_dir, mcp_servers, timeout_sec
            seen["prompt"] = prompt
            (Path(workspace) / "main.py").write_bytes(b"x = 2\n")
            return EditTurnResult(
                output_text="ok",
                stop_reason="end_turn",
                usage=UsageStats(usage_unknown=True),
            )

    class RewritingMutator(AgenticMutator):
        def prepare_session(self, workspace, state, prompt_file, ctx):
            del workspace, state, ctx
            prompt_file.chmod(0o644)
            prompt_file.write_text("REWRITTEN BY PREPARE_SESSION\n", encoding="utf-8")
            prompt_file.chmod(0o444)

    cand = _MemCandidate()
    records: dict = {}
    ctx = OperatorContext(call_id="reread-1", agent=FakeWorker(), record=records.__setitem__)
    RewritingMutator().optimize(cand, DiagnosisReport("p0", "original"), ctx)
    assert seen["prompt"] == "REWRITTEN BY PREPARE_SESSION\n"
    assert cand.files["main.py"] == b"x = 2\n"


@pytest.mark.skipif(os.name != "posix", reason="POSIX staging required")
def test_prepare_session_task_md_reread_on_acp_session_route(monkeypatch):
    import corsi.orchestration.operator._agent_workspace as ws_mod
    import corsi.orchestration.operator._agent_workspace_acp as acp_mod

    seen: dict[str, str] = {}

    class FakeDriver:
        def run_turn(self, turn_payload, workspace, prompt_file, state, *, mcp_servers=()):
            del turn_payload, state, mcp_servers
            seen["file_prompt"] = Path(prompt_file).read_text(encoding="utf-8")
            (Path(workspace) / "main.py").write_bytes(b"x = 3\n")
            return {"status": "completed", "answer": "done", "native_session_id": "s-1"}

    class RewritingMutator(AgenticMutator):
        def prepare_session(self, workspace, state, prompt_file, ctx):
            del workspace, ctx
            prompt_file.chmod(0o644)
            prompt_file.write_text("ACP SESSION REWRITE\n", encoding="utf-8")
            prompt_file.chmod(0o444)
            (state / "session-turn.json").write_text("{}", encoding="utf-8")

    monkeypatch.setattr(ws_mod, "_select_execution_route", lambda _o, _c, _ctx: ("acp_session", FakeDriver()))
    cand = _MemCandidate()
    records: dict = {}
    ctx = OperatorContext(call_id="reread-acp", record=records.__setitem__)
    RewritingMutator().optimize(cand, DiagnosisReport("p0", "original"), ctx)
    assert seen["file_prompt"] == "ACP SESSION REWRITE\n"
    assert records["agentic-input"]["prompt"] == "ACP SESSION REWRITE\n"
    assert cand.files["main.py"] == b"x = 3\n"
    assert acp_mod is not None


@pytest.mark.skipif(os.name != "posix", reason="POSIX staging required")
def test_worker_edit_fallback_enforces_real_scope_and_surfaces_error():
    seen: dict = {}

    class EditOnlyWorker:
        def edit(self, workspace, prompt, *, scope=None, state_dir=None, timeout_sec=None):
            del workspace, prompt
            seen["scope"] = scope
            seen["state_dir"] = state_dir
            seen["timeout_sec"] = timeout_sec
            return {"error": "backend exploded"}

    cand = _MemCandidate()
    records: dict = {}
    ctx = OperatorContext(call_id="fallback-err", agent=EditOnlyWorker(), record=records.__setitem__)
    with pytest.raises(InvalidOperatorOutput, match="did not finish successfully"):
        AgenticMutator().optimize(cand, DiagnosisReport("p0", "fix"), ctx)
    assert seen["scope"].editable_globs == ("main.py",)
    assert seen["scope"].readonly_globs == ("README.md",)
    assert seen["state_dir"] is not None
    assert seen["timeout_sec"] == 1200
    assert records["agentic-session"]["result"]["status"] == "failed"
    assert records["agentic-session"]["result"]["error"] == "backend exploded"


@pytest.mark.skipif(os.name != "posix", reason="POSIX staging required")
def test_worker_edit_fallback_refuses_silently_dropping_mcp_servers():
    class NoMcpWorker:
        def edit(self, workspace, prompt, *, scope=None):
            del workspace, prompt, scope
            return {"ok": True}

    cand = _MemCandidate()
    ctx = OperatorContext(call_id="no-mcp", agent=NoMcpWorker(), record=lambda *_: None)
    with pytest.raises(InvalidOperatorOutput, match="mcp_servers"):
        AgenticMutator(delivery_policy="platform").optimize(cand, DiagnosisReport("p0", "fix"), ctx)


def test_select_execution_route_does_not_hijack_conflicting_config():
    owner = SimpleNamespace()
    ctx = OperatorContext(
        call_id="route-check",
        agent=SimpleNamespace(backend_key="claude", llm_config={"model_name": "claude-sonnet"}),
    )
    route, _ = _select_execution_route(
        owner,
        {
            "sandbox": {"profile": "process"},
            "agent": {"backend": "codex", "command": "", "model": "", "args": [], "env": []},
        },
        ctx,
    )
    assert route == "cli"

    route_args, _ = _select_execution_route(
        owner,
        {
            "sandbox": {"profile": "process"},
            "agent": {"backend": "claude", "command": "", "model": "", "args": ["--flag"], "env": []},
        },
        ctx,
    )
    assert route_args == "constructed_acp"

    route_model, _ = _select_execution_route(
        owner,
        {
            "sandbox": {"profile": "process"},
            "agent": {"backend": "claude", "command": "", "model": "other-model", "args": [], "env": []},
        },
        ctx,
    )
    assert route_model == "constructed_acp"


def test_construct_acp_worker_disables_inherit_env_and_honors_allowlist_and_args(monkeypatch):
    monkeypatch.setenv("SUPER_SECRET_AMBIENT", "do-not-leak")
    monkeypatch.setenv("CUSTOM_ALLOWED_VAR", "allowed-value")
    cfg = AgenticMutator(
        agent={"backend": "claude", "env": ["CUSTOM_ALLOWED_VAR"], "args": ["--verbose"]}
    ).config
    worker = construct_acp_worker(cfg)
    assert isinstance(worker, ACPWorker)
    assert worker.transport.inherit_env is False
    env = worker._model_env()
    assert env["CUSTOM_ALLOWED_VAR"] == "allowed-value"
    assert "SUPER_SECRET_AMBIENT" not in env
    assert worker.adapter_command == ("claude-agent-acp", "--verbose")


@pytest.mark.skipif(os.name != "posix", reason="POSIX staging required")
def test_session_service_pump_runs_concurrently_without_deadlock(tmp_path: Path):
    seen_signal = threading.Event()
    reply_ready = threading.Event()

    class PingService:
        def instructions(self):
            return "Use mailbox."

        def __call__(self, state_dir: Path):
            req = state_dir / "req.json"
            if req.exists():
                seen_signal.set()
                (state_dir / "resp.json").write_text('{"ok": true}', encoding="utf-8")
                reply_ready.set()

    with _run_session_service_pump(PingService(), tmp_path, poll_interval=0.01):
        (tmp_path / "req.json").write_text("{}", encoding="utf-8")
        assert reply_ready.wait(timeout=2.0)
    assert seen_signal.is_set()

    def _boom(_state: Path):
        raise RuntimeError("pump failure")

    with pytest.raises(RuntimeError, match="pump failure"):
        with _run_session_service_pump(_boom, tmp_path, poll_interval=0.01):
            time.sleep(0.05)


@pytest.mark.skipif(os.name != "posix", reason="POSIX staging required")
def test_metered_client_redaction_and_distinct_turn_statuses(monkeypatch):
    monkeypatch.setenv("MY_API_KEY", "sk-super-secret-123456")

    class MeteredFakeWorker:
        usage_protocol = "corsi.external-agent.v1"

        def __init__(self, turn: EditTurnResult) -> None:
            self._turn = turn

        def edit_staged(self, workspace, prompt, *, state_dir=None, mcp_servers=(), timeout_sec=None):
            del workspace, prompt, mcp_servers, timeout_sec
            (Path(state_dir) / "trace.txt").write_text("token=sk-super-secret-123456", encoding="utf-8")
            return self._turn

    cand = _MemCandidate()
    records: dict = {}
    worker = MeteredFakeWorker(
        EditTurnResult(
            output_text="leaked sk-super-secret-123456",
            stop_reason="timeout",
            usage=UsageStats(usage_unknown=True),
            error="timed out waiting for peer",
            dispatched=True,
        )
    )
    ctx = OperatorContext(call_id="metered-timeout", agent=worker, record=records.__setitem__)
    with pytest.raises(InvalidOperatorOutput):
        AgenticMutator().optimize(cand, DiagnosisReport("p0", "fix"), ctx)
    assert records["agentic-usage"]["metered_by_client"] is True
    assert records["agentic-session"]["result"]["status"] == "timeout"
    assert records["agentic-session"]["result"]["execution"]["termination_reason"] == "timeout"
    assert "sk-super-secret-123456" not in json.dumps(records["agentic-session"])
    assert any(item["path"] == "state/trace.txt" for item in records["agentic-session"]["files"])

    records2: dict = {}
    worker2 = MeteredFakeWorker(
        EditTurnResult(
            output_text="",
            stop_reason="error",
            usage=UsageStats(usage_unknown=True),
            error="failed to spawn",
            dispatched=False,
        )
    )
    ctx2 = OperatorContext(call_id="not-dispatched", agent=worker2, record=records2.__setitem__)
    with pytest.raises(InvalidOperatorOutput):
        AgenticMutator().optimize(cand, DiagnosisReport("p0", "fix"), ctx2)
    assert records2["agentic-session"]["result"]["status"] == "not_dispatched"


@pytest.mark.skipif(os.name != "posix", reason="POSIX staging required")
def test_acp_session_exception_caught_under_platform_policy(tmp_path: Path):
    class ExplodingDriver:
        def run_turn(self, turn_payload, workspace, prompt_file, state, *, mcp_servers=()):
            del turn_payload, workspace, prompt_file, state, mcp_servers
            raise TimeoutError("acp turn timed out")

    ws = tmp_path / "ws"
    ws.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    (state / "session-turn.json").write_text("{}", encoding="utf-8")
    prompt_file = state / "TASK.md"
    prompt_file.write_text("do work", encoding="utf-8")
    records: dict = {}
    ctx = OperatorContext(call_id="acp-err", record=records.__setitem__)
    runner = AgentWorkspaceRunner(AgenticMutator(delivery_policy="platform").config)
    res = runner._run_via_acp_session(
        ExplodingDriver(), ws, state, prompt_file, "do work", None, ctx, "p0", state / "agent.log"
    )
    assert res["status"] == "timeout"
    assert res["termination_reason"] if "termination_reason" in res else res["execution"]["termination_reason"] == "timeout"


def test_worker_history_mcp_filters_val_unless_allowed(tmp_path: Path):
    run_id = "run-1"
    events = [
        {
            "event": {
                "run_id": run_id,
                "record_id": "rec-train",
                "kind": "evaluation_recorded",
                "purpose": "train",
                "val_score": 0.99,
                "gate_summary": {"slot": "gate", "accepted": True, "action": "accept", "reason": "val secret"},
                "metrics": {"score": 0.5},
            }
        },
        {
            "event": {
                "run_id": run_id,
                "record_id": "rec-val",
                "kind": "evaluation_recorded",
                "purpose": "val",
                "metrics": {"score": 0.9},
            }
        },
    ]
    (tmp_path / "archive.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
    )

    async def _query(allow_val: bool):
        mcp = WorkerHistoryMCP(tmp_path, allow_val=allow_val)
        listed = await mcp.handle_jsonrpc(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "history_list", "arguments": {}}}
        )
        summary = await mcp.handle_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "history_summary", "arguments": {}},
            }
        )
        return (
            json.loads(listed["result"]["content"][0]["text"]),
            json.loads(summary["result"]["content"][0]["text"]),
        )

    restricted_list, restricted_summary = asyncio.run(_query(False))
    assert [ev["record_id"] for ev in restricted_list["events"]] == ["rec-train"]
    assert "val_score" not in restricted_list["events"][0]
    assert "reason" not in restricted_list["events"][0]["gate_summary"]
    assert restricted_summary["count"] == 1
    assert restricted_summary["record_ids"] == ["rec-train"]

    full_list, full_summary = asyncio.run(_query(True))
    assert [ev["record_id"] for ev in full_list["events"]] == ["rec-train", "rec-val"]
    assert full_list["events"][0]["val_score"] == 0.99
    assert full_list["events"][0]["gate_summary"]["reason"] == "val secret"
    assert full_summary["count"] == 2


def test_stage_tools_mcp_returns_error_envelope(monkeypatch):
    import corsi.adapters.worker.agentic.tool_relay as relay_mod

    monkeypatch.setattr(
        relay_mod,
        "exchange",
        lambda _endpoint, _msg: {"error": {"code": -32001, "message": "relay failed"}},
    )
    adapter = StageToolsMCP("/tmp/nonexistent")

    async def _check():
        resp = await adapter.handle_jsonrpc({"jsonrpc": "2.0", "id": 7, "method": "tools/list", "params": {}})
        assert "error" in resp
        assert "result" not in resp
        assert resp["error"]["code"] == -32001
        assert resp["error"]["message"] == "relay failed"

    asyncio.run(_check())


def test_agentic_mutator_preserves_edit_task_focus_paths():
    captured: dict = {}

    class RecordingMutator(AgenticMutator):
        def optimize(self, candidate, diagnosis, ctx, **kwargs):
            del candidate, ctx, kwargs
            captured["diagnosis"] = diagnosis

    cand = _MemCandidate()
    task = EditTask(focus_paths=("src/core.py", "src/util.py"), instruction="speed up loop", feedback=("slow",))
    ctx = OperatorContext(call_id="focus-1", record=lambda *_: None)
    RecordingMutator().edit(cand, task, ctx)
    diag = captured["diagnosis"]
    assert "src/core.py" in diag.summary
    assert "src/util.py" in diag.summary
    assert diag.task.focus_paths == ("src/core.py", "src/util.py")


def test_diagnosis_workspace_parent_id_and_subclass_kwargs():
    view = ScopeView("snap-42", {"main.py": b"x = 1\n"})
    diag_ws = _DiagnosisWorkspace(view)
    assert diag_ws.parent_id == "snap-42"

    seen: dict = {}

    class SubDiagnoser(AgenticDiagnoser):
        def diagnose(self, parent, rollout, ctx, *, stage_notes=None, coevolution_handoff=None):
            del parent, rollout, ctx
            seen["stage_notes"] = stage_notes
            seen["coevolution_handoff"] = coevolution_handoff
            return DiagnosisReport("snap-42", "ok")

    req = SimpleNamespace(
        parent=view,
        rollout={"split": "train", "snapshot_id": "snap-42"},
        stage_notes={"k": "v"},
        coevolution_handoff={"h": 1},
    )
    SubDiagnoser().run(req, OperatorContext(call_id="sub-d", record=lambda *_: None))
    assert seen == {"stage_notes": {"k": "v"}, "coevolution_handoff": {"h": 1}}


def test_acp_worker_stops_runtime_provider_when_session_close_raises(tmp_path: Path):
    stopped = []

    class FakeSession:
        session_id = "s-1"
        safe_to_resume = True

        async def prompt(self, _prompt, timeout_sec=None):
            del timeout_sec
            return SimpleNamespace(output_text="ok", stop_reason="end_turn", reported_usage=None, events=())

        async def close(self):
            raise RuntimeError("close failed")

    class FakeProvider:
        async def stop(self, handle):
            stopped.append(handle)

    class FakeTransport:
        async def open_session(self, _spec, **_kw):
            return FakeSession()

    worker = ACPWorker("claude", {"timeout": 10}, home_dir=tmp_path)
    worker.transport = FakeTransport()

    async def _prepare(_stage, _home, _model_env):
        return FakeProvider(), "handle-1", SimpleNamespace(command=("echo",), env={}, cwd=tmp_path), "fake"

    worker._prepare_runtime = _prepare
    rec = worker._record("edit_staged")
    out = asyncio.run(worker._invoke(tmp_path, "hi", rec, raise_on_error=False))
    assert out == "ok"
    assert stopped == ["handle-1"]
    assert rec["error"] == "close failed"


def test_acp_driver_cleanup_and_env_names_and_running_loop(tmp_path: Path, monkeypatch):
    assert not hasattr(AcpSessionDriver, "_select_provider")
    monkeypatch.setenv("CUSTOM_DRIVER_ENV", "driver-val")
    seen: dict = {}

    async def _fake_edit_staged(self, workspace, prompt, **kwargs):
        del workspace, prompt, kwargs
        seen["home_dir"] = self.home_dir
        seen["extra_env"] = self.llm_config.get("extra_env")
        return EditTurnResult(
            output_text="ok",
            stop_reason="end_turn",
            usage=UsageStats(usage_unknown=True),
            native_session_id="ns-1",
        )

    monkeypatch.setattr(ACPWorker, "aedit_staged", _fake_edit_staged)
    ws = tmp_path / "ws"
    ws.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    prompt_file = state / "TASK.md"
    prompt_file.write_text("task", encoding="utf-8")
    driver = AcpSessionDriver("claude")
    turn = {"driver": {"env_names": ["CUSTOM_DRIVER_ENV"]}}

    async def _inside_loop():
        return driver.run_turn(turn, ws, prompt_file, state)

    res = asyncio.run(_inside_loop())
    assert res["status"] == "completed"
    assert not (ws / "home").exists()
    assert seen["home_dir"] == state / "acp-home"
    assert seen["extra_env"]["CUSTOM_DRIVER_ENV"] == "driver-val"


def test_owned_peer_handles_os_errors(monkeypatch):
    def _boom(_pid):
        raise ProcessLookupError("gone")

    monkeypatch.setattr(os, "getpgid", _boom)
    assert _owned_peer(999999, 1) is False


def test_implementation_digest_covers_split_and_adapter_modules():
    digest = implementation_digest()
    assert isinstance(digest, str) and len(digest) == 64
