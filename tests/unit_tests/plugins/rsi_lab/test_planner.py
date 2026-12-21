# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Boundaries of the built-in Lab planning runtime."""

import asyncio
import json

import pytest

from apps.rsi_lab import planner
from apps.rsi_lab.agent_service import Tasks


def test_connection_never_combines_managed_endpoint_with_ambient_key(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-test")
    core = planner.load_api().load_core()
    model = {"model": "experiment", "base_url": "https://example.org/v1"}
    core.save_model_env(tmp_path, model)
    with pytest.raises(planner.PlanningError, match="配置模型"):
        planner.connection(tmp_path, "planning")
    core.save_model_env(tmp_path, {"api_key": "managed-test"})
    config = planner.connection(tmp_path, "planning")
    assert config == dict(model, model="planning", api_key="managed-test")
    assert planner.connection(tmp_path, "")["model"] == "experiment"


def test_tools_restrict_skills_and_check_registered_templates(tmp_path):
    folder = tmp_path / ".agents/skills/corsi-experiment/references"
    folder.mkdir(parents=True)
    (folder / "methods.md").write_text("methods", encoding="utf-8")
    tools = {}

    class Bundle:
        def register_tool(self, schema, call, *, delegable):
            assert not delegable
            tools[schema["name"]] = call

    row = {"path": "examples/search.yaml", "benchmark": "searchqa", "max_attempts": 1}
    events = []
    planner.register_tools(Bundle(), tmp_path, {"templates": [row], "methods": []}, events.append)
    assert set(tools) == {"read_skill", "list_templates", "inspect_template", "check_plan"}
    args = {"skill": "corsi-experiment", "reference": "references/methods.md"}
    assert asyncio.run(tools["read_skill"](args, None)) == "methods"
    for ref in ("../SKILL.md", "references/../../request.txt", "references/methods.py", "C:/model.env"):
        with pytest.raises(ValueError):
            asyncio.run(tools["read_skill"](dict(args, reference=ref), None))
    with pytest.raises(ValueError):
        asyncio.run(tools["read_skill"](dict(args, skill="other"), None))
    assert json.loads(asyncio.run(tools["inspect_template"]({"path": row["path"]}, None))) == row
    assert "已注册" in asyncio.run(tools["check_plan"]({"plan": {"base": "unknown"}}, None))
    plan = {"base": row["path"], "max_attempts": 1}
    assert "通过" in asyncio.run(tools["check_plan"]({"plan": plan}, None))
    assert all("unknown" not in event for event in events)


def test_runtime_binding_preserves_legacy_sessions_and_rejects_switches(tmp_path):
    tasks = Tasks(tmp_path)
    directory = tmp_path / "experiment-assistant" / ("a" * 32)
    try:
        assert tasks.binding(directory, "", "") == ("liteagent", "")
        assert tasks.binding(tmp_path / "dataset-imports" / "fixture", "", "") == ("codex", "")
        with pytest.raises(ValueError):
            tasks.binding(directory, "unknown", "")
        tasks.db.execute("INSERT INTO tasks VALUES ('old',?, 'run','first','completed',0,NULL)", (str(directory),))
        assert tasks.binding(directory, "", "") == ("codex", "")
        with pytest.raises(ValueError, match="新建对话"):
            tasks.binding(directory, "liteagent", "")
    finally:
        tasks.db.close()


@pytest.mark.parametrize(
    "answer", ["```not json```", "[]", '{"question":"' + "a" * 33000 + '"}'], ids=["bad", "array", "large"]
)
def test_invalid_results_never_publish_a_plan(tmp_path, answer):
    with pytest.raises(planner.PlanningError):
        planner.publish(tmp_path, 2, answer)
    assert not (tmp_path / "plan-v2.json").exists()


def test_extract_plan_and_reply_handles_prose_and_structured_steps(tmp_path):
    prose_answer = (
        "我将采用 SearchQA LiteAgent 模板运行 2 轮优化。\n\n"
        '```json\n{"base": "examples/search.yaml", "max_attempts": 2}\n```'
    )
    reply = planner.publish(tmp_path, 1, prose_answer)
    assert reply == "我将采用 SearchQA LiteAgent 模板运行 2 轮优化。"
    assert json.loads((tmp_path / "plan.json").read_text(encoding="utf-8")) == {
        "base": "examples/search.yaml",
        "max_attempts": 2,
    }

    bare_tail = '已核对模板参数：\n{"question": "请确认测试题数"}'
    parsed, bare_reply = planner.extract_plan_and_reply(bare_tail)
    assert parsed == {"question": "请确认测试题数"}
    assert bare_reply == "已核对模板参数："

    folder = tmp_path / ".agents/skills/corsi-experiment"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("skill-doc", encoding="utf-8")
    tools = {}

    class Bundle:
        def register_tool(self, schema, call, *, delegable):
            assert not delegable
            tools[schema["name"]] = call

    stream_events = []
    planner.register_tools(
        Bundle(),
        tmp_path,
        {"templates": [{"path": "examples/search.yaml", "benchmark": "searchqa"}], "methods": []},
        lambda _msg: None,
        event_sink=stream_events.append,
    )
    asyncio.run(tools["read_skill"]({"skill": "corsi-experiment"}, None))
    skill_steps = [e for e in stream_events if e.get("type") == "step" and e.get("kind") == "skill"]
    assert [e["status"] for e in skill_steps] == ["running", "done"]
    assert skill_steps[0]["id"] == skill_steps[1]["id"]
    assert skill_steps[0]["label"] == "读取技能 · corsi-experiment"

