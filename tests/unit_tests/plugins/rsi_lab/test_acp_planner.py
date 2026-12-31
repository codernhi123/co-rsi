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
    _DraftPermissionHandler,
    _reject_execute_run,
    _strip_json_fence,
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


def _save_connection(core, root, key="sk-secret-env-only"):
    profile = dict(id="test", name="Test", api_key=key, model="test-model", base_url="https://example.invalid/v1")
    data = dict(revision="", profiles=[profile], default_id="test", roles={})
    core.models.save(root, core.read_settings(root), data, core.write_managed_json)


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
def test_planner_mcp_scoped_tools_and_path_traversal_guard(tmp_path: Path) -> None:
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

    plan = {"base": "examples/searchqa/recipe.yaml", "max_attempts": 1}
    marker = workspace / "turn.json"
    marker.write_text('{"revision":2,"readonly":false}')
    with pytest.raises(ValueError):
        tools.submit_plan(1, plan)
    assert not tools.submit_plan(2, {"base": "missing"})["valid"]
    assert tools.submit_plan(2, plan)["submitted"]
    assert json.loads((workspace / "plan-v2.json").read_text()) == plan
    with pytest.raises(FileExistsError):
        tools.submit_plan(2, plan)
    marker.write_text('{"revision":3,"readonly":true}')
    with pytest.raises(ValueError):
        tools.submit_plan(3, plan)


@pytest.mark.unit
def test_live_case_check_uses_only_registered_templates_and_the_current_turn(tmp_path):
    root = _setup_repo_root(tmp_path)
    core = load_api().load_core()
    job_id = "c" * 32
    directory = core.lab_state_dir(root) / "experiment-assistant" / job_id
    workspace = _setup_workspace(directory)
    template = "examples/searchqa/recipe.yaml"
    core.write_managed_json(directory / "status.json", dict(id=job_id, status="planning", revision=1))
    core.write_managed_json(workspace / "turn.json", dict(revision=1))
    server = make_server(root, 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        tools = PlannerWorkspaceTools(workspace, root, server.server_port)
        with pytest.raises(ValueError):
            tools.check_case(1, "../outside.yaml")
        with pytest.raises(ValueError):
            tools.check_case(2, template)
        jobs = core.read_jobs(root)
        assert "docker_required" in tools.check_case(1, template)
        with pytest.raises(ValueError, match="查询失败"):
            tools.check_case(1, template, "not-supported")
        assert core.read_jobs(root) == jobs
        core.write_managed_json(directory / "status.json", dict(id=job_id, status="review", revision=1))
        with pytest.raises(ValueError):
            tools.check_case(1, template)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.unit
def test_run_tools_follow_the_bound_turn_and_never_execute(tmp_path: Path, monkeypatch):
    core = load_api().load_core()
    root = _setup_repo_root(tmp_path)
    job = "b" * 32
    directory = core.lab_state_dir(root) / "experiment-assistant" / job
    workspace = _setup_workspace(directory)
    tools = PlannerWorkspaceTools(workspace, root)
    assert "仅评估模板" in tools.read_skill("corsi-lab")
    name = "assistant-" + job[:16]
    core.write_managed_json(directory / "status.json", dict(id=job, run_name=name, revision=3))
    marker = workspace / "turn.json"
    marker.write_text('{"revision":3,"readonly":true,"actions":["resume"]}')
    jobs = {"jobs": {name: {"host": True, "status": "failed", "current_step": "prepare"}}}
    core.write_managed_json(core.lab_state_dir(root) / "jobs.json", jobs)
    logs = root / "local_runs" / name / "logs"
    logs.mkdir(parents=True)
    (logs / "lab-prepare.log").write_text("ImportError: demo_dep missing api_key=test_sensitive")
    outside = tmp_path / "other.log"
    outside.write_text("Error: outside workspace")
    (logs / "lab-run.log").symlink_to(outside)
    with pytest.raises(ValueError, match="过期"):
        tools.inspect_run(2, "logs")
    assert tools.inspect_run(3, "status")["status"] == "failed"
    text = json.dumps(tools.inspect_run(3, "logs"))
    assert "demo_dep" in text and "test_sensitive" not in text and "outside workspace" not in text
    (logs / "lab-prepare.log").write_text("ImportError: updated")
    assert "updated" in json.dumps(tools.inspect_run(3, "logs"))
    assert "diagnostics" not in tools.inspect_run(3, "metrics")
    with pytest.raises(ValueError):
        tools.propose_control(3, "start")
    with pytest.raises(ValueError):
        tools.propose_control(2, "resume")
    assert tools.propose_control(3, "resume") == {"pending_confirmation": "resume", "executed": False}
    assert core.read_jobs(root) == jobs
    core.write_managed_json(directory / "status.json", dict(id=job, run_name=name, revision=4))
    with pytest.raises(ValueError, match="更新"):
        tools.inspect_run(3, "logs")

    original = core.describe_run

    def replaced(*args, **kwargs):
        detail = original(*args, **kwargs)
        jobs["jobs"][name]["experiment_uid"] = "replacement"
        core.write_managed_json(core.lab_state_dir(root) / "jobs.json", jobs)
        return detail

    monkeypatch.setattr(core, "describe_run", replaced)
    marker.write_text('{"revision":4,"readonly":true}')
    with pytest.raises(ValueError, match="原实验已移除"):
        tools.inspect_run(4, "logs")


@pytest.mark.unit
def test_swarm_receives_the_catalog_without_tool_discovery(tmp_path: Path) -> None:
    workspace = _setup_workspace(tmp_path)
    template = "examples/swebench/jiuwenswarm-baseline-smoke.yaml"
    catalog = {"templates": [{"path": template, "benchmark": "swebench", "max_attempts": 0}]}
    (workspace / "catalog.json").write_text(json.dumps(catalog))
    request = "我想要跑一个最简单的SWE-Bench事例"
    (tmp_path / "request.txt").write_text(request, encoding="utf-8")
    driver = AcpPlannerDriver(tmp_path, load_api().load_core())
    try:
        prompt = driver._build_prompt(tmp_path, {"planner_runtime": "jiuwenswarm"}, 1)
        assert request in prompt and template in prompt and "mcp_corsi-lab-planner_submit_plan" in prompt
        assert "仅评估模板" in prompt
    finally:
        driver.close()


@pytest.mark.unit
def test_extract_plan_and_reply_handles_pure_fenced_and_trailing_json() -> None:
    plan, reply = extract_plan_and_reply('{"base": "a.yaml", "max_attempts": 1}')
    assert plan == {"base": "a.yaml", "max_attempts": 1} and reply == ""

    fenced = '建议先跑一轮基线。\n```json\n{"base": "a.yaml", "max_attempts": 0}\n```'
    plan, reply = extract_plan_and_reply(fenced)
    assert plan == {"base": "a.yaml", "max_attempts": 0}
    assert "建议先跑一轮基线" in reply
    example = "示例\n```python\nprint(42)\n```"
    assert _strip_json_fence(example) == example
    assert _strip_json_fence(fenced) == reply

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
    _save_connection(core, root)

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
            if "提议恢复" in text:
                tools = PlannerWorkspaceTools(job_dir / "workspace", root)
                tools.propose_control(5, "resume")
                return TurnResult(output_text="请确认恢复。", stop_reason="end_turn", events=()), False, None
            if "分析失败" in text:
                return TurnResult(output_text="验证阶段超时。", stop_reason="end_turn", events=()), False, None
            if "空输出" in text:
                on_event(AgentEvent(kind="message", payload={"text": "先检查一下"}, timestamp=0.0))
                on_event(AgentEvent(kind="tool_call", payload={"title": "inspect_run"}, timestamp=0.0))
                return TurnResult(output_text="", stop_reason="max_turns", events=()), False, None
            if text.startswith("请直接回答上一条需求"):
                return TurnResult(output_text="", stop_reason="end_turn"), False, None
            if "如何评估" in text:
                answer = '{"answer":"按正确率评估。"}'
                return TurnResult(output_text=answer, stop_reason="end_turn", events=()), False, None
            if on_event is not None:
                on_event(AgentEvent(kind="tool_call", payload={"title": "list_templates"}, timestamp=0.0, step_id="s1"))
                on_event(
                    AgentEvent(kind="tool_result", payload={"title": "list_templates"}, timestamp=0.0, step_id="s1")
                )
                on_event(AgentEvent(kind="thought", payload={"text": "检查 SearchQA 模板"}, timestamp=0.0))
                content = {"type": "text", "text": "建议使用 "}
                on_event(AgentEvent(kind="message", payload={"content": content}, timestamp=0.0))
                on_event(AgentEvent(kind="message", payload={"text": "SearchQA 跑 1 轮。"}, timestamp=0.0))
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
        assert any(u["stream"]["text"] == "建议使用 " for u in updates)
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

        run_name = "assistant-" + job_dir.name[:16] + "-v2"
        frozen = root / "local_runs" / run_name / "input/resolved-experiment.yaml"
        frozen.parent.mkdir(parents=True)
        frozen.write_bytes(original)

        def describe(root, name, *, read_only):
            assert name == run_name and read_only
            return {
                "status": "failed",
                "status_detail": "timeout api_key=hidden",
                "resume_available": True,
                "metrics": {"val": {"acc": 0.25}},
                "job": {"secret": "private"},
            }

        monkeypatch.setattr(core, "describe_run", describe)
        job = dict(run_name=run_name, started_at="first", experiment="test.yaml")
        monkeypatch.setattr(core, "read_jobs", lambda root: dict(jobs={run_name: job}))
        history = [{"role": "assistant", "text": "已生成评估方案"}]
        result.update(status="started", run_name=run_name, history=history, experiment=job["experiment"])
        result.update(core.models.planner_binding(root, "liteagent", ""))
        core.write_managed_json(job_dir / "status.json", result)
        assistant = api.load_experiment_assistant()
        view = assistant.plan_experiment(core, driver.launch, root, "分析失败", 0, job_dir.name, 3)
        deadline = time.monotonic() + 5
        while view["status"] == "planning" and time.monotonic() < deadline:
            time.sleep(0.01)
            view = assistant.status(core, root, job_dir.name)
        assert assistant.conversation_for_run(core, root, run_name)["id"] == job_dir.name
        assert assistant.conversation_for_run(core, root, run_name + "-branch") is None
        assert assistant.conversation_for_run(core, root, run_name[:-1] + "3") is None
        assert view["can_chat"] and not view["can_revise"]
        assert view["status"] == "started" and view["run_name"] == run_name
        assert view["history"][-1]["text"] == "验证阶段超时。"
        prompt = created_hosts[0].prompts[-1]
        assert len(created_hosts) == 1
        assert "分析失败" in prompt and "已生成评估方案" not in prompt
        assert "timeout" in prompt and "0.25" in prompt and "hidden" not in prompt and "private" not in prompt
        assert not (job_dir / "workspace" / "plan-v4.json").exists()

        (job_dir / "request.txt").write_text("提议恢复", encoding="utf-8")
        state = core.read_managed_json(job_dir / "status.json")
        state.update(revision=5, status="planning")
        core.write_managed_json(job_dir / "status.json", state)
        assistant._run(core, driver.launch, root, job_dir, 0)
        proposal = assistant.status(core, root, job_dir.name)
        assert proposal["status"] == "started" and proposal["proposal"] == "resume"
        assert proposal["run_name"] == run_name
        assert not (job_dir / "workspace" / "plan-v5.json").exists()

        (job_dir / "request.txt").write_text("空输出", encoding="utf-8")
        assert driver.launch(job_dir, revision=6) == 1
        assert len(created_hosts[0].prompts) == 7
        last_receipt = core.read_managed_json(job_dir / "agent-session.json")
        assert not last_receipt["stream"]["reply"]
        assert "未返回内容" in last_receipt["progress"]
        assert not (job_dir / "workspace" / "plan-v6.json").exists()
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
    [
        ToolSideEffect.READ_ONLY,
        ToolSideEffect.WRITE_CONFIG,
        ToolSideEffect.EXECUTE_RUN,
        ToolSideEffect.UNKNOWN,
    ],
)
def test_deny_all_permission_handler_denies_side_effect(effect: ToolSideEffect) -> None:
    import asyncio

    handler = _DenyAllPermissionHandler()
    decision = asyncio.run(handler.decide(PermissionRequest("s1", 1, "tool_x", side_effect=effect)))
    assert decision.outcome == "cancelled"
    assert "tool_x" in (decision.reason or "")


@pytest.mark.unit
@pytest.mark.parametrize(
    ("name", "effect", "expected"),
    [
        ("submit_plan", ToolSideEffect.WRITE_CONFIG, "selected"),
        ("propose_control", ToolSideEffect.WRITE_CONFIG, "selected"),
        ("submit_plan", ToolSideEffect.EXECUTE_RUN, "cancelled"),
        ("submit_plan", ToolSideEffect.UNKNOWN, "cancelled"),
        ("write_file", ToolSideEffect.WRITE_CONFIG, "cancelled"),
    ],
)
def test_draft_permission_handler_limits_writes(name, effect, expected):
    import asyncio

    request = PermissionRequest("s1", 1, name, side_effect=effect)
    assert asyncio.run(_DraftPermissionHandler().decide(request)).outcome == expected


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
    _save_connection(core, root)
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
@pytest.mark.parametrize("name", ["liteagent", "jiuwenswarm"])
def test_lab_ignores_ambient_and_repository_model_credentials(tmp_path: Path, monkeypatch, name) -> None:
    root = _setup_repo_root(tmp_path)
    api = load_api()
    core = api.load_core()
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("BASE_URL", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-env-only")
    monkeypatch.setenv("OPENAI_API_BASE", "https://fallback.invalid/v1")
    monkeypatch.setenv("MODEL_NAME", "fallback-model")
    monkeypatch.setenv("CORSI_MODEL_API_KEY", "unused")
    monkeypatch.setenv("CORSI_JUDGE_MODEL", "wrong-judge")
    monkeypatch.setenv("UV_ENV_FILE", "unused.env")
    driver = AcpPlannerDriver(root, core)
    try:
        (root / ".env").write_text("MODEL_NAME=wrong\nOPENAI_API_KEY=unused\nOPENAI_BASE_URL=https://other.invalid")
        assert core.resolve_env_file(root) is None
        with pytest.raises(PlanningError, match="环境配置"):
            driver._resolve_model_env(name, "", {})
        _save_connection(core, root, key="user-saved")
        resolved = driver._resolve_model_env("liteagent", "", {})
        assert resolved["OPENAI_MODEL"] == "test-model" and resolved["OPENAI_API_KEY"] == "user-saved"
        env = core.models.pipeline_environment(core.resolve_env_file(root))
        assert all(name not in env for name in ("OPENAI_API_BASE", "OPENAI_API_KEY", "MODEL_NAME"))
        assert not {"CORSI_MODEL_API_KEY", "CORSI_JUDGE_MODEL", "UV_ENV_FILE"}.intersection(env)
        assert Path(env["CORSI_MODEL_ENV_FILE"]).name == "default.env"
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


@pytest.mark.unit
def test_running_chat_stream_and_cancel_keep_lab_process_visible(tmp_path: Path, monkeypatch):
    import asyncio

    root = _setup_repo_root(tmp_path)
    server = make_server(root, port=0)
    core = server.api.load_core()
    assistant = server.api.load_experiment_assistant()
    job_id = "e" * 32
    name = "assistant-" + job_id[:16]
    directory = core.lab_state_dir(root) / "experiment-assistant" / job_id
    workspace = _setup_workspace(directory)
    (directory / "request.txt").write_text("解释一下当前进度")
    (root / "local_runs" / name).mkdir()
    jobs = {"jobs": {name: {"host": True, "status": "running", "current_step": "run"}}}
    core.write_managed_json(core.lab_state_dir(root) / "jobs.json", jobs)
    monkeypatch.setitem(core._PIPELINES, (root, name), threading.current_thread())
    _save_connection(core, root, "test")
    closed = threading.Event()

    class WaitingHost:
        session_id = None

        async def start(self, *args, **kwargs):
            self.session_id = "stream-session"
            return self.session_id

        async def send_message(self, prompt, *, on_event, **kwargs):
            content = {"type": "text", "text": "正在**评测**"}
            on_event(AgentEvent(kind="message", payload={"content": content}, timestamp=0.0))
            await asyncio.sleep(30)

        async def close(self):
            closed.set()

    monkeypatch.setattr(server.planner_driver, "_host_factory", lambda _: WaitingHost())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/api/experiment-assistant"
    state = dict(
        id=job_id, kind="experiment-assistant", revision=2, planner_runtime="liteagent", planner_model="",
        status="planning",
        run_name=name, history=[{"role": "user", "text": "解释一下当前进度"}],
    )
    try:
        assistant._start_planning(core, server.agent_launcher, root, directory, state, 0)
        with urllib.request.urlopen(f"{url}/stream?id={job_id}", timeout=10) as stream:
            frames = (json.loads(line[6:]) for line in stream if line.startswith(b"data: "))
            for frame in frames:
                assert frame["status"] == "planning", frame
                if frame.get("stream", {}).get("text"):
                    break
            assert frame["can_cancel"] and frame["stream"]["text"] == "正在**评测**"
            tools = PlannerWorkspaceTools(workspace, root, server.server_port)
            assert tools.inspect_run(2, "status")["status"] == "running"
            with pytest.raises(ValueError, match="更新"):
                assistant.cancel_generation(core, root, job_id, 1)
            data = json.dumps(dict(id=job_id, revision=2, action="cancel")).encode()
            req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=5) as response:
                assert json.load(response)["success"]
            final = list(frames)[-1]
        assert final["status"] == "started" and final["can_chat"]
        assert final["history"][-1]["text"] == "已停止生成。"
        assert closed.is_set() and job_id not in server.planner_driver._sessions
        assert tools.inspect_run(2, "status")["status"] == "running"
        original = core.describe_run

        def history(workspace_root, run_name, *, read_only):
            assert workspace_root == root and run_name == name and read_only
            detail = original(workspace_root, run_name, read_only=True)
            detail["attempts"] = [
                dict(attempt_id=f"a{i}", stages={"select": "done", "raw": "private"}, raw="private")
                for i in range(12)
            ]
            return detail

        monkeypatch.setattr(core, "describe_run", history)
        first = tools.inspect_run(2, "attempts")
        second = tools.inspect_run(2, "attempts", first["page"]["next_offset"])
        assert first["attempts"][0] == {"attempt_id": "a0", "stages": {"select": "done"}}
        assert [row["attempt_id"] for row in second["attempts"]] == ["a10", "a11"]
        assert "private" not in str((first, second))
        assert second["page"] == dict(offset=10, total=12, next_offset=None)
        assert core.read_jobs(root)["jobs"][name]["status"] == "running"
        core.write_managed_json(directory / "status.json", dict(state, revision=3))
        with pytest.raises(ValueError, match="查询失败"):
            tools.inspect_run(2, "status")
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.unit
@pytest.mark.parametrize("section", ["evaluations", "batches", "versions", "calls", "events"])
def test_run_archive_queries_are_scoped_and_expose_only_projected_fields(section):
    from corsi.lab.planner_context import run_facts

    row = dict(attempt_id="early", snapshot_id="s1", raw="private", message="private", metrics={"score": 1})
    detail = {k: [row] for k in ("evaluations", "evaluation_progress", "versions", "calls", "events")}
    detail.update(selected_version="s1", config=dict(
        backend="liteagent", api_key="private", operators=dict(select="best", secret="private"),
        orchestrator_config=dict(num_epochs=3, token="private"),
    ))
    assert run_facts(detail, "config")["config"] == dict(
        backend="liteagent", operators=dict(select="best"), orchestrator=dict(num_epochs=3),
    )
    facts = run_facts(detail, section)
    assert facts[section][0]["attempt_id"] == "early" and "private" not in str(facts)
    assert facts["page"] == dict(offset=0, total=1, next_offset=None)
    assert not run_facts(detail, section, 1)[section]
    assert run_facts(detail, "versions")["selected_version"] == "s1"
    assert run_facts(detail, "evaluations")["evaluations"][0]["metrics"] == {"score": 1}


@pytest.mark.unit
@pytest.mark.parametrize("section, offset", [("raw", 0), ("calls", -1), ("logs", 1), ("events", True)])
def test_run_archive_rejects_invalid_scope_or_offset(section, offset):
    from corsi.lab.planner_context import run_facts

    with pytest.raises(ValueError):
        run_facts({}, section, offset)


@pytest.mark.unit
@pytest.mark.parametrize("section", ["summary", "status", "metrics"])
def test_searchqa_exposes_full_split_counts_independently_of_sampled_batches(section):
    from corsi.lab.planner_context import run_facts

    counts = dict(train=6, val=3, test=3)
    batches = [dict(split=split, question_count=3) for split in ("val", "train", "train", "test")]
    detail = dict(config=dict(counts=counts), evaluation_progress=batches)
    facts = run_facts(detail, section)
    assert facts["dataset"] == dict(split_counts=counts, total_questions=12)
    assert facts["evaluation_batches"] == 4 and facts["evaluation_progress"] == batches
    detail["evaluation_progress"] = batches * 3
    facts = run_facts(detail, section)
    assert facts["dataset"]["total_questions"] == 12 and facts["evaluation_progress_truncated"]
    assert len(facts["evaluation_progress"]) == 6 and facts["evaluation_batches"] == 12
    detail["config"] = dict(counts={"train": 6, "val": None, "sample": "private"})
    assert run_facts(detail, section)["dataset"] == {"split_counts": {"train": 6}}


@pytest.mark.unit
def test_run_summary_distinguishes_test_progress_from_dataset_size():
    from corsi.lab.planner_context import run_facts

    detail = {
        "optimization_flow": "evaluation",
        "config": {"counts": {"train": 2, "val": 1, "test": 1}},
        "evaluation_progress": [{"split": "test", "question_count": 1, "evaluated_questions": 0, "raw": "private"}],
        "events": [{"kind": "agent_tool_started", "tool_kind": "search", "message": "private"}] * 8,
        "usage": {"summary": {"tokens": 125, "complete": False}},
    }
    summary = run_facts(detail, "summary")
    assert summary["dataset"] == {"split_counts": {"train": 2, "val": 1, "test": 1}, "total_questions": 4}
    assert summary["evaluation_progress"] == [{"split": "test", "question_count": 1, "evaluated_questions": 0}]
    assert summary["recent_activity"] == [{"kind": "agent_tool_started", "tool_kind": "search"}] * 3
    assert summary["usage"] == {"tokens": 125, "complete": False}
    assert "private" not in str(summary)


@pytest.mark.unit
@pytest.mark.parametrize("cross_boundary", [False, True])
def test_planner_redacts_split_credentials_before_stream_and_history(tmp_path, monkeypatch, cross_boundary):
    from corsi.lab.acp_planner import _MAX_REPLY_CHARS

    api = load_api()
    core = api.load_core()
    assistant = api.load_experiment_assistant()
    job = "d" * 32
    directory = assistant._directory(core, tmp_path, job)
    _setup_workspace(directory)
    key = "Fake-Credential-for-Planner"
    prefix = "进" * (_MAX_REPLY_CHARS - len(key) + 1) if cross_boundary else ""
    (tmp_path / ".env").write_text(
        f"OPENAI_API_KEY={key}\nOPENAI_BASE_URL=https://example.invalid/v1\nMODEL_NAME=demo\n"
    )
    _save_connection(core, tmp_path, key)

    class Host:
        session_id = "session"

        async def start(self, spec, **kwargs):
            assert spec.env["OPENAI_API_KEY"] == key
            return self.session_id

        async def send_message(self, prompt, *, on_event, **kwargs):
            on_event(AgentEvent(kind="tool_call", payload={"title": "read " + key}, timestamp=0))
            for chunk in (prefix + key[:10], key[10:]):
                on_event(AgentEvent(kind="thought", payload={"text": chunk}, timestamp=0))
                content = {"type": "text", "text": chunk}
                on_event(AgentEvent(kind="message", payload={"content": content}, timestamp=0))
            return TurnResult(output_text=prefix + key, stop_reason="end_turn"), False, None

        async def close(self):
            pass

    state = dict(
        id=job, kind="experiment-assistant", revision=1, status="planning", planner_runtime="liteagent",
        planner_model="", history=[dict(role="user", text="hello")],
    )
    assistant._save(core, directory, state)
    driver = AcpPlannerDriver(tmp_path, core, host_factory=lambda _: Host())
    updates = []

    def launch(path, port, *, on_update, **kwargs):
        def observe(value):
            on_update(value)
            updates.append(assistant.stream_state(core, tmp_path, job)[0])

        return driver.launch(path, port, on_update=observe, **kwargs)

    try:
        assistant._ACTIVE.add(directory)
        assistant._run(core, launch, tmp_path, directory, 0)
        assert updates and key[:10].lower() not in json.dumps(updates).lower()
        final = assistant.status(core, tmp_path, job)
        assert final["history"][-1]["text"] == prefix + "[REDACTED]"
        stored = assistant.events(core, tmp_path, job, 0)
        assert key[:10].lower() not in json.dumps(stored).lower()
        # Verify both persisted copies from this stream.
        for filename in ("agent-session.json", "status.json"):  # test-lint: allow-loop
            assert key[:10].lower() not in (directory / filename).read_text().lower()
    finally:
        driver.close()
