# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline unit tests for planner_mcp, AcpPlannerDriver, and standalone SSE streaming."""

from __future__ import annotations

import ast
import json
import threading
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from corsi.contracts.acp import (
    AgentEvent,
    PermissionRequest,
    ToolSideEffect,
    TransportInterruptedError,
    TurnResult,
)
from corsi.lab.acp_planner import (
    AcpPlannerDriver,
    PlanningError,
    _default_planner_host,
    _DenyAllPermissionHandler,
    _reject_execute_run,
    extract_plan_and_reply,
)
from corsi.lab.planner_mcp import PlannerWorkspaceTools
from corsi.lab.server import capabilities, load_api, make_server
from tests.support.paths import PROJECT


def _setup_workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    for skill in ("corsi-experiment", "corsi-adapter"):
        skill_dir = workspace / ".agents" / "skills" / skill
        (skill_dir / "references").mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(f"# {skill}\n", encoding="utf-8")
        (skill_dir / "references" / "guide.md").write_text("guide", encoding="utf-8")
    catalog = {
        "templates": [
            {
                "path": "examples/searchqa/recipe.yaml",
                "benchmark": "searchqa",
                "backend": "liteagent",
                "method": "gepa",
                "frozen_only": False,
                "optimization_objects": ["harness"],
                "max_attempts": 3,
                "counts": {"train": 8, "val": 4, "test": 4},
            }
        ],
        "methods": ["gepa", "ahe"],
    }
    (workspace / "catalog.json").write_text(json.dumps(catalog), encoding="utf-8")
    return workspace


def _setup_repo_root(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "corsi").mkdir(parents=True)
    exp = root / "examples" / "searchqa" / "recipe.yaml"
    exp.parent.mkdir(parents=True)
    exp.write_text(
        yaml.safe_dump(
            {
                "name": "searchqa-pilot",
                "target": {"kind": "agent", "backend": "liteagent"},
                "evaluation": {
                    "benchmark": {
                        "use": "searchqa",
                        "variant": "skillopt-hard-f1",
                        "config": {"counts": {"train": 8, "val": 4, "test": 4}},
                    }
                },
                "loop": {"max_attempts": 3, "budget": {"token_limit": 10000}},
            }
        ),
        encoding="utf-8",
    )
    for skill in ("corsi-experiment", "corsi-adapter"):
        folder = root / ".agents" / "skills" / skill
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(skill, encoding="utf-8")
    return root


@pytest.mark.unit
def test_planner_mcp_four_read_only_tools_and_path_traversal_guard(tmp_path: Path) -> None:
    workspace = _setup_workspace(tmp_path)
    tools = PlannerWorkspaceTools(workspace)

    assert "corsi-experiment" in tools.read_skill("corsi-experiment")
    assert "guide" in tools.read_skill("corsi-experiment", "references/guide.md")
    with pytest.raises(ValueError, match="未知技能"):
        tools.read_skill("other-skill")
    with pytest.raises(ValueError, match="Markdown"):
        tools.read_skill("corsi-experiment", "../secret.txt")
    with pytest.raises(ValueError, match="Markdown"):
        tools.read_skill("corsi-experiment", "references/../../etc/passwd")

    listing = tools.list_templates()
    assert listing["methods"] == ["gepa", "ahe"]
    assert listing["templates"][0]["path"] == "examples/searchqa/recipe.yaml"

    detail = tools.inspect_template("examples/searchqa/recipe.yaml")
    assert detail["benchmark"] == "searchqa"
    with pytest.raises(ValueError, match="找不到"):
        tools.inspect_template("examples/missing.yaml")

    good = tools.check_plan({"base": "examples/searchqa/recipe.yaml", "max_attempts": 1})
    assert good["valid"] is True and good["template"] == "examples/searchqa/recipe.yaml"

    bad = tools.check_plan({"base": "examples/missing.yaml", "max_attempts": 1})
    assert bad["valid"] is False and "模板" in bad["error"]


@pytest.mark.unit
def test_extract_plan_and_reply_handles_pure_fenced_and_trailing_json() -> None:
    plan, reply = extract_plan_and_reply('{"base": "a.yaml", "max_attempts": 1}')
    assert plan == {"base": "a.yaml", "max_attempts": 1} and reply == ""

    fenced = '建议先跑一轮基线。\n```json\n{"base": "a.yaml", "max_attempts": 0}\n```'
    plan, reply = extract_plan_and_reply(fenced)
    assert plan == {"base": "a.yaml", "max_attempts": 0}
    assert "建议先跑一轮基线" in reply

    bare = '可以澄清一下数据规模。\n{"question": "需要跑多少轮？"}'
    plan, reply = extract_plan_and_reply(bare)
    assert plan == {"question": "需要跑多少轮？"}
    assert "澄清" in reply

    with pytest.raises(PlanningError):
        extract_plan_and_reply("no json here")


@pytest.mark.unit
def test_acp_planner_driver_streams_events_reuses_session_and_rejects_execute_run(tmp_path: Path, monkeypatch) -> None:
    root = _setup_repo_root(tmp_path)
    api = load_api()
    core = api.load_core()
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-env-only")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("MODEL_NAME", "test-model")

    class FakeHost:
        def __init__(self, on_confirm):
            self.on_confirm = on_confirm
            self.session_id = None
            self.started_specs = []
            self.prompts = []
            self.closed = False

        async def start(self, spawn_spec, *, cwd, inject_corsi_mcp=True, extra_mcp_servers=(), timeout_sec=15.0):
            assert inject_corsi_mcp is False
            assert len(extra_mcp_servers) == 1 and extra_mcp_servers[0].name == "corsi-lab-planner"
            assert all("sk-secret-env-only" not in arg for arg in spawn_spec.command)
            assert spawn_spec.env.get("OPENAI_API_KEY") == "sk-secret-env-only"
            # Verify EXECUTE_RUN is always denied by the planning permission callback.
            card = SimpleNamespace(
                request=PermissionRequest("s1", 1, "run_start", side_effect=ToolSideEffect.EXECUTE_RUN),
                summary_text="blocked",
                plan=None,
            )
            decision = self.on_confirm(card)
            assert decision.outcome == "cancelled"
            self.started_specs.append(spawn_spec)
            self.session_id = "sess-fake-1"
            return self.session_id

        async def send_message(self, text, *, on_event=None, max_turns=None, timeout_sec=None):
            self.prompts.append(text)
            if "如何评估" in text:
                answer = '{"answer":"按正确率评估。"}'
                return TurnResult(output_text=answer, stop_reason="end_turn", events=()), False, None
            if on_event is not None:
                on_event(AgentEvent(kind="tool_call", payload={"title": "list_templates"}, timestamp=0.0, step_id="s1"))
                on_event(
                    AgentEvent(kind="tool_result", payload={"title": "list_templates"}, timestamp=0.0, step_id="s1")
                )
                on_event(AgentEvent(kind="thought", payload={"text": "检查 SearchQA 模板"}, timestamp=0.0))
                on_event(AgentEvent(kind="message", payload={"text": "建议使用 SearchQA 跑 1 轮。"}, timestamp=0.0))
            output = '建议使用 SearchQA 跑 1 轮。\n```json\n{"base":"examples/searchqa/recipe.yaml","max_attempts":1}\n```'
            return TurnResult(output_text=output, stop_reason="end_turn", events=()), False, None

        async def cancel(self, *, grace_timeout_sec=3.0):
            return None

        async def close(self):
            self.closed = True

    created_hosts: list[FakeHost] = []

    def factory(on_confirm):
        h = FakeHost(on_confirm)
        created_hosts.append(h)
        return h

    driver = AcpPlannerDriver(root, core, host_factory=factory)
    try:
        info = driver.planners()
        assert info["default"] == "liteagent"
        assert any(row["id"] == "liteagent" and row["available"] for row in info["runtimes"])

        job_dir = root / "local_runs" / ".rsi_lab" / "experiment-assistant" / ("a" * 32)
        (job_dir / "workspace").mkdir(parents=True)
        (job_dir / "request.txt").write_text("跑一轮 SearchQA", encoding="utf-8")
        core.write_managed_json(
            job_dir / "status.json",
            {"id": "a" * 32, "kind": "experiment-assistant", "revision": 1, "planner_runtime": "liteagent"},
        )

        updates = []
        rc = driver.launch(job_dir, runtime="liteagent", revision=1, on_update=updates.append)
        assert rc == 0
        assert (job_dir / "workspace" / "plan.json").is_file()
        assert any(u["steps"] for u in updates)
        assert any("检查 SearchQA 模板" in u["stream"]["reasoning"] for u in updates)
        receipt = json.loads((job_dir / "agent-session.json").read_text(encoding="utf-8"))
        assert "建议使用 SearchQA" in receipt["stream"]["reply"]
        assert "```" not in receipt["stream"]["reply"]

        # Second revision reuses live session without spawning a new host.
        (job_dir / "request.txt").write_text("改成 2 轮", encoding="utf-8")
        core.write_managed_json(
            job_dir / "status.json",
            {"id": "a" * 32, "kind": "experiment-assistant", "revision": 2, "planner_runtime": "liteagent"},
        )
        rc2 = driver.launch(job_dir, action="revise", runtime="liteagent", revision=2)
        assert rc2 == 0
        assert len(created_hosts) == 1
        assert len(created_hosts[0].prompts) == 2
        last_plan = job_dir / "workspace" / "plan-v2.json"
        original = last_plan.read_bytes()

        # A conversational turn must reach the shared job without creating a new plan.
        (job_dir / "request.txt").write_text("如何评估？", encoding="utf-8")
        state = core.read_managed_json(job_dir / "status.json")
        state.update(revision=3, planner_model="", status="planning", prior_review={"preview": "name: sample"})
        core.write_managed_json(job_dir / "status.json", state)
        api.load_experiment_assistant()._run(core, driver.launch, root, job_dir, 0)
        result = core.read_managed_json(job_dir / "status.json")
        assert result["status"] == "review", result["message"]
        assert result["reply"] == "按正确率评估。"
        assert result["preview"] == "name: sample"
        assert not (job_dir / "workspace" / "plan-v3.json").exists()
        assert last_plan.read_bytes() == original
    finally:
        driver.close()
    assert created_hosts[0].closed is True


@pytest.mark.unit
def test_standalone_server_sse_and_no_agent_flag(tmp_path: Path, monkeypatch) -> None:
    root = _setup_repo_root(tmp_path)
    disabled = make_server(root, port=0, agent_enabled=False)
    thread_d = threading.Thread(target=disabled.serve_forever, daemon=True)
    thread_d.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{disabled.server_port}/api/meta", timeout=5) as resp:
            meta = json.loads(resp.read().decode("utf-8"))
        assert meta["capabilities"]["assistant"] is False
    finally:
        disabled.shutdown()
        disabled.server_close()

    def fake_launcher(directory: Path, _port: int, *, action: str = "run", runtime: str = "", model: str = "", revision: int = 1, on_update=None) -> int:
        if on_update is not None:
            on_update({"steps": [{"id": "s1", "kind": "tool", "label": "查询模板", "status": "done"}], "stream": {"seq": 1, "text": "规划中", "reasoning": "", "reply": "规划完成"}})
        (directory / "workspace" / "plan.json").write_text(
            json.dumps({"base": "examples/searchqa/recipe.yaml", "max_attempts": 1}),
            encoding="utf-8",
        )
        return 0

    server = make_server(root, port=0, launcher=fake_launcher, agent_enabled=True)
    core = server.api.load_core()
    monkeypatch.setattr(core, "_check_yaml_schema", lambda *args, **kwargs: {})
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        req = urllib.request.Request(
            f"{base}/api/experiment-assistant",
            data=json.dumps({"action": "plan", "prompt": "跑一轮 SearchQA"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            created = json.loads(resp.read().decode("utf-8"))
        assert created["success"] is True and created["id"]

        with urllib.request.urlopen(f"{base}/api/experiment-assistant/stream?id={created['id']}", timeout=10) as resp:
            body = resp.read().decode("utf-8")
        assert "event: done" in body

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with urllib.request.urlopen(f"{base}/api/experiment-assistant?id={created['id']}", timeout=5) as resp:
                status = json.loads(resp.read().decode("utf-8"))
            if status["status"] != "planning":
                assert status["status"] == "review"
                break
            time.sleep(0.05)
        else:
            pytest.fail("Job remained in planning state")
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.unit
@pytest.mark.parametrize(
    "effect",
    [ToolSideEffect.READ_ONLY, ToolSideEffect.WRITE_CONFIG, ToolSideEffect.EXECUTE_RUN],
)
def test_deny_all_permission_handler_denies_side_effect(effect: ToolSideEffect) -> None:
    import asyncio

    handler = _DenyAllPermissionHandler()
    decision = asyncio.run(handler.decide(PermissionRequest("s1", 1, "tool_x", side_effect=effect)))
    assert decision.outcome == "cancelled"
    assert "tool_x" in (decision.reason or "")


@pytest.mark.unit
def test_deny_all_permission_handler_denies_all_side_effects() -> None:
    host = _default_planner_host(_reject_execute_run)
    assert isinstance(host._permission_handler, _DenyAllPermissionHandler)


@pytest.mark.unit
def test_orphaned_planning_job_fails_without_relaunching(tmp_path: Path) -> None:
    root = _setup_repo_root(tmp_path)
    calls = 0

    def never_called(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        return 0

    server = make_server(root, port=0, launcher=never_called, agent_enabled=True)
    core = server.api.load_core()
    job_id = "c" * 32
    job_dir = core.lab_state_dir(root) / "experiment-assistant" / job_id
    (job_dir / "workspace").mkdir(parents=True)
    core.write_managed_json(
        job_dir / "status.json",
        {"id": job_id, "kind": "experiment-assistant", "revision": 1, "status": "planning", "message": "运行中"},
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        with urllib.request.urlopen(f"{base}/api/experiment-assistant?id={job_id}", timeout=5) as resp:
            got = json.loads(resp.read().decode("utf-8"))
        assert got["status"] == "failed" and "中断" in got["message"]
        with urllib.request.urlopen(f"{base}/api/experiment-assistant/stream?id={job_id}", timeout=5) as resp:
            body = resp.read().decode("utf-8")
        assert "event: done" in body and '"failed"' in body
        assert calls == 0
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.unit
def test_acp_planner_surfaces_errors_and_drops_cancelled_session(tmp_path: Path, monkeypatch) -> None:
    root = _setup_repo_root(tmp_path)
    api = load_api()
    core = api.load_core()
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-env-only")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("MODEL_NAME", "test-model")
    mode = {"value": "timeout"}

    class FakeHost:
        def __init__(self, _on_confirm):
            self.session_id = None
            self.closed = False

        async def start(self, *_args, **_kwargs):
            self.session_id = "sess-err-1"
            return self.session_id

        async def send_message(self, *_args, **_kwargs):
            if mode["value"] == "timeout":
                raise TransportInterruptedError("interrupted", timed_out=True)
            if mode["value"] == "planning_error":
                raise PlanningError("固定规划错误")
            return TurnResult(output_text="", stop_reason="cancelled", events=()), False, None

        async def cancel(self, *, grace_timeout_sec=3.0):
            return None

        async def close(self):
            self.closed = True

    driver = AcpPlannerDriver(root, core, host_factory=FakeHost)
    try:
        job_dir = root / "local_runs" / ".rsi_lab" / "experiment-assistant" / ("d" * 32)
        (job_dir / "workspace").mkdir(parents=True)
        (job_dir / "request.txt").write_text("跑一轮 SearchQA", encoding="utf-8")
        core.write_managed_json(
            job_dir / "status.json",
            {"id": "d" * 32, "kind": "experiment-assistant", "revision": 1, "planner_runtime": "liteagent"},
        )

        assert driver.launch(job_dir, runtime="liteagent", revision=1) == 1
        receipt = json.loads((job_dir / "agent-session.json").read_text(encoding="utf-8"))
        assert "超时" in receipt["progress"]
        assert "d" * 32 not in driver._sessions

        mode["value"] = "planning_error"
        assert driver.launch(job_dir, runtime="liteagent", revision=1) == 1
        receipt = json.loads((job_dir / "agent-session.json").read_text(encoding="utf-8"))
        assert receipt["progress"] == "固定规划错误"
        assert "d" * 32 not in driver._sessions

        mode["value"] = "cancel"
        assert driver.launch(job_dir, runtime="liteagent", revision=1) == 130
        receipt = json.loads((job_dir / "agent-session.json").read_text(encoding="utf-8"))
        assert "取消" in receipt["progress"]
        assert "d" * 32 not in driver._sessions
    finally:
        driver.close()


@pytest.mark.unit
def test_dataset_agent_disabled_when_backed_by_acp_planner(tmp_path: Path) -> None:
    root = _setup_repo_root(tmp_path)
    server = make_server(root, port=0, agent_enabled=True)
    try:
        assert server.planner_driver is not None
        assert capabilities(server)["dataset_agent"] is False
    finally:
        server.server_close()


@pytest.mark.unit
def test_acp_planner_accepts_openai_api_base_fallback(tmp_path: Path, monkeypatch) -> None:
    root = _setup_repo_root(tmp_path)
    api = load_api()
    core = api.load_core()
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("BASE_URL", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-env-only")
    monkeypatch.setenv("OPENAI_API_BASE", "https://fallback.invalid/v1")
    monkeypatch.setenv("MODEL_NAME", "fallback-model")
    driver = AcpPlannerDriver(root, core)
    try:
        resolved = driver._resolve_model_env("liteagent", "", {})
        assert resolved["OPENAI_BASE_URL"] == "https://fallback.invalid/v1"
        assert resolved["OPENAI_MODEL"] == "fallback-model"
    finally:
        driver.close()


@pytest.mark.unit
def test_plugin_directory_has_zero_corsi_imports() -> None:
    plugin_dir = PROJECT / "plugins" / "rsi-lab"
    for path in sorted(plugin_dir.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("corsi"), f"{path} imports {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("corsi"), f"{path} imports from {node.module}"
