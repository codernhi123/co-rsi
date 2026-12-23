# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise the real LiteAgent against an offline Chat Completions endpoint."""

import json
import threading
import time

import pytest

from corsi.lab.agent_client import AgentClient
from corsi.lab.agent_service import make_server as make_agent
from corsi.lab.server import attach_agent, make_server
from tests.support.replay import chat_json_response, chat_sse_frame, dynamic_replay_server
from tests.system_tests.plugins.rsi_lab.test_standalone import request, serving

pytestmark = pytest.mark.replay_e2e


def _native_plan_responder(req):
    data = req.body or {}
    message = {"role": "assistant", "content": None}
    if req.call_index == 0:
        message["tool_calls"] = [
            {
                "id": "read-adapter",
                "type": "function",
                "function": {"name": "read_skill", "arguments": json.dumps({"skill": "corsi-adapter"})},
            }
        ]
    elif req.call_index == 1:
        message["content"] = json.dumps({"question": "运行几轮？"})
    else:
        message["content"] = json.dumps({"base": "examples/search.yaml", "max_attempts": 2})
    return {
        "status": 200,
        "body_json": chat_json_response(
            message=message,
            finish_reason="tool_calls" if message.get("tool_calls") else "stop",
            usage={"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
            model=data.get("model"),
            response_id="offline",
        ),
    }


def wait_for_plan(endpoint, body):
    status, job = request(endpoint, body)
    assert status == 200, job
    deadline = time.monotonic() + 160
    while job["status"] == "planning" and time.monotonic() < deadline:
        threading.Event().wait(0.2)
        status, job = request(endpoint + "?id=" + job["id"])
        assert status == 200, job
    return job


def test_standalone_native_planning(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    for folder in ("corsi/application/catalog", "examples"):
        (root / folder).mkdir(parents=True)
    (root / "corsi/application/catalog/official_cases.json").write_text(
        json.dumps({"configurations": {"searchqa": "examples/search.yaml"}, "artifacts": {}}), encoding="utf-8"
    )
    for skill in ("corsi-experiment", "corsi-adapter"):
        folder = root / ".agents/skills" / skill
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text("offline " + skill, encoding="utf-8")
    (root / "examples/search.yaml").write_text(
        "name: searchqa-pilot\ntarget: {kind: agent, backend: liteagent}\n"
        "evaluation:\n  benchmark: {use: searchqa, variant: skillopt-hard-f1, config: {counts: {train: 8, val: 4, test: 4}}}\n"
        "loop: {max_attempts: 3}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    agent = make_agent(root, 0)
    client = AgentClient(root, agent.server_port)
    web = make_server(root, 0)
    core = web.api.load_core()
    starts = []
    monkeypatch.setattr(core, "_check_yaml_schema", lambda *args, **kwargs: {})
    monkeypatch.setattr(core, "start_run", lambda _, payload: starts.append(payload))
    with dynamic_replay_server(_native_plan_responder) as model, serving(agent), serving(web) as base:
        attach_agent(web, client)
        assert request(base + "/api/meta")[1]["capabilities"]["planners"]["default"] == "liteagent"
        core.save_model_env(root, {"api_key": "offline-key", "base_url": model.base_url, "model": "experiment"})
        endpoint = base + "/api/experiment-assistant"
        job = wait_for_plan(endpoint, {"action": "plan", "prompt": "规划 SearchQA", "planner_model": "planning"})
        assert job["status"] == "clarify", job
        assert job["planner_runtime"] == "liteagent" and job["can_revise"]
        assert "读取技能 · corsi-adapter" in job["events"]
        assert "加载技能 · corsi-experiment" not in job["events"]
        assert "corsi-experiment" in model.requests[0]["body"]["messages"][0]["content"]
        assert "offline-key" not in json.dumps(job)
        assert model.requests[0]["path"] == "/v1/chat/completions"
        assert {tool["function"]["name"] for tool in model.requests[0]["body"]["tools"]} == {
            "list_templates",
            "inspect_template",
            "read_skill",
            "check_plan",
        }
        assert model.requests[1]["body"]["messages"][-1]["content"] == "offline corsi-adapter"
        revise = {"action": "plan", "id": job["id"], "prompt": "两轮", "revision": 1}
        assert request(endpoint, dict(revise, planner_model="other", planner_runtime="liteagent"))[0] == 400
        job = wait_for_plan(endpoint, revise)
        assert job["status"] == "review" and job["revision"] == 2, job
        assert len(model.requests) == 3 and all(req["body"]["model"] == "planning" for req in model.requests)
        prompt = model.requests[-1]["body"]["messages"][-1]["content"]
        assert all(text in prompt for text in ("规划 SearchQA", "运行几轮？", "两轮"))
        start = {"id": job["id"], "action": "start", "revision": 2}
        assert request(endpoint, start)[0] == 400
        assert request(endpoint, dict(start, revision=1, confirm=True))[0] == 400
        assert not starts
        assert request(endpoint, dict(start, confirm=True))[1]["status"] == "started"
        assert len(starts) == 1
    agent.tasks.db.close()


def _chunked_plan_responder(req):
    model_name = (req.body or {}).get("model")
    if req.call_index == 0:
        chunks = [
            {
                "role": "assistant",
                "reasoning_content": "先检查适配器技能。",
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call-adapter",
                        "type": "function",
                        "function": {"name": "read_skill", "arguments": '{"skill":'},
                    }
                ],
            },
            {"tool_calls": [{"index": 0, "function": {"arguments": '"corsi-adapter"}'}}]},
        ]
        finish = "tool_calls"
    else:
        chunks = [
            {"role": "assistant", "reasoning_content": "模板已核对，准备回复。"},
            {"content": "我将选用 SearchQA 模板运行 2 轮。"},
            {"content": '\n\n```json\n{"base":"examples/search.yaml","max_attempts":2}\n```'},
        ]
        finish = "stop"
    sse_chunks = [
        chat_sse_frame(delta=delta, finish_reason=None, model=model_name, response_id="stream-offline")
        for delta in chunks
    ]
    sse_chunks.append(
        chat_sse_frame(delta={}, finish_reason=finish, model=model_name, response_id="stream-offline")
    )
    sse_chunks.append("data: [DONE]\n\n")
    return {"status": 200, "sse_chunks": sse_chunks}


def test_standalone_native_streaming_sse_and_events(tmp_path, monkeypatch):
    from urllib.parse import urlencode
    from urllib.request import ProxyHandler, Request, build_opener

    root = tmp_path.resolve()
    for folder in ("corsi/application/catalog", "examples"):
        (root / folder).mkdir(parents=True)
    (root / "corsi/application/catalog/official_cases.json").write_text(
        json.dumps({"configurations": {"searchqa": "examples/search.yaml"}, "artifacts": {}}), encoding="utf-8"
    )
    for skill in ("corsi-experiment", "corsi-adapter"):
        folder = root / ".agents/skills" / skill
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text("offline " + skill, encoding="utf-8")
    (root / "examples/search.yaml").write_text(
        "name: searchqa-pilot\ntarget: {kind: agent, backend: liteagent}\n"
        "evaluation:\n  benchmark: {use: searchqa, variant: skillopt-hard-f1, config: {counts: {train: 8, val: 4, test: 4}}}\n"
        "loop: {max_attempts: 3}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    agent = make_agent(root, 0)
    client = AgentClient(root, agent.server_port)
    web = make_server(root, 0)
    core = web.api.load_core()
    monkeypatch.setattr(core, "_check_yaml_schema", lambda *args, **kwargs: {})
    with dynamic_replay_server(_chunked_plan_responder) as model, serving(agent), serving(web) as base:
        attach_agent(web, client)
        core.save_model_env(root, {"api_key": "offline-key", "base_url": model.base_url, "model": "experiment"})
        status, initial = request(base + "/api/experiment-assistant", {"action": "plan", "prompt": "规划 SearchQA"})
        assert status == 200, initial
        stream_url = f"{base}/api/experiment-assistant/stream?{urlencode({'root': str(root), 'id': initial['id']})}"
        req = Request(stream_url, headers={"Accept": "text/event-stream"})
        frames = []
        with build_opener(ProxyHandler({})).open(req, timeout=120) as resp:
            assert "text/event-stream" in resp.headers.get("Content-Type", "")
            ev_name = "message"
            data_lines = []
            while True:
                raw = resp.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if not line:
                    if data_lines:
                        frames.append((ev_name, json.loads("\n".join(data_lines))))
                        data_lines.clear()
                        if frames[-1][0] == "done":
                            break
                    ev_name = "message"
                    continue
                if line.startswith("event:"):
                    ev_name = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
        assert frames and frames[-1][0] == "done"
        final_job = frames[-1][1]
        assert final_job["status"] == "review", final_job
        assert final_job["reply"] == "我将选用 SearchQA 模板运行 2 轮。"
        assert "先检查适配器技能。" in final_job["stream"]["reasoning"]
        assert any(s.get("kind") == "skill" and "corsi-adapter" in s.get("label", "") for s in final_job["steps"])
    agent.tasks.db.close()
