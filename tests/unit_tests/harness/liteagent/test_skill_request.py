# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Resource policy, edits, Train projection and frozen resource integrity."""

import pytest

from corsi.harness.liteagent import materialize_benchmark


def test_new_skill_directory_is_visible_in_actual_task_model_request(tmp_path):
    import asyncio

    from corsi.harness.liteagent import LiteAgent
    from tests.support.liteagent_http import provider

    source = materialize_benchmark(tmp_path / "source", profile="benchmark-evolution")
    (source / "skills/new").mkdir()
    (source / "skills/new/SKILL.md").write_text(
        "---\nname: new\ndescription: REUSABLE_DISCOVERY_MARKER\n---\nLEARNED_DIRECTORY_BODY\n"
    )
    working = tmp_path / "work"
    working.mkdir()
    requests = []

    def transform(response):
        if not any(m["role"] == "tool" for m in requests[-1]["messages"]):
            response["choices"][0].update(
                finish_reason="tool_calls",
                message=dict(
                    role="assistant",
                    content=None,
                    tool_calls=[
                        dict(
                            id="skill",
                            type="function",
                            function=dict(name="read_skill", arguments='{"skill":"new"}'),
                        ),
                        dict(
                            id="outside",
                            type="function",
                            function=dict(name="read_skill", arguments='{"skill":"../../outside"}'),
                        ),
                    ],
                ),
            )

    with provider(transform=transform) as (llm, recorded):
        requests = recorded
        result = asyncio.run(
            LiteAgent(dict(source_dir=str(source), llm=llm, max_turns=2, timeout=20)).run(
                "Test skill catalog", working_dir=working
            )
        )
    assert result.status == "finished", result.error_message
    assert "REUSABLE_DISCOVERY_MARKER" in str(requests[0]["messages"])
    assert "LEARNED_DIRECTORY_BODY" not in str(requests[0]["messages"])
    assert any(t["function"]["name"] == "read_skill" for t in requests[0]["tools"])
    assert any(m["role"] == "tool" and "LEARNED_DIRECTORY_BODY" in str(m["content"]) for m in requests[-1]["messages"])
    assert any(
        m["role"] == "tool" and "Choose a Skill from the current catalog" in m["content"]
        for m in requests[-1]["messages"]
    )


@pytest.mark.parametrize("budget", [4])
def test_candidate_rails_and_delegation_share_budget_and_isolate_history(tmp_path, monkeypatch, budget):
    import json
    from types import SimpleNamespace

    from corsi.adapters.target.harness.agent import AgentTarget
    from corsi.contracts.benchmark import AdapterError
    from corsi.substrate.storage.snapshot_store import (
        FileRules,
        FileState,
        SnapshotStore,
        build_snapshot,
    )
    from tests.support.liteagent_http import provider

    candidate = materialize_benchmark(tmp_path / "candidate", profile="benchmark-evolution")
    path = candidate / "agent.yaml"
    path.write_text(
        path.read_text().replace("tools: [shell]", "tools: [probe]") + "rails: [review]\nsub_agents: [evidence]\n"
    )
    (candidate / "tools/probe.py").write_text(
        "TOOLS = [{'name':'probe','description':'CANDIDATE"
        "_TOOL_SCHEMA','parameters':{'type':'object'}}]\n"
        "async def probe(args, invocation):\n    return 'CANDIDATE_TOOL_RESULT'\n"
    )
    (candidate / "rails").mkdir(exist_ok=True)
    (candidate / "sub_agents").mkdir()
    (candidate / "sub_agents/evidence.md").write_text(
        "---\nname: evidence\ndescription: Verify"
        " evidence\ntools: [read_skill, not_granted, delegate]\n"
        "max_turns: 2\n---\nCheck each claim against the evidence in your assignment.\n"
    )
    (candidate / "rails/review.py").write_text(
        """from openjiuwen.core.single_agent.rail.base import AgentRail, ModelCallInp\
uts, ToolCallInputs

class Rail(AgentRail):
    async def before_model_call(self, ctx):
        assert isinstance(ctx.inputs, ModelCallInputs)
        ctx.inputs.messages[0]["content"] += " RAIL_MARKER"

    async def after_model_call(self, ctx):
        if not ctx.inputs.response.tool_calls:
            ctx.inputs.response.content += " confirmed"

    async def before_tool_call(self, ctx):
        assert isinstance(ctx.inputs, ToolCallInputs)
        if ctx.inputs.tool_name != "delegate":\n            return\n        ctx.input\
s.tool_args = '{"name":"evidence",\
"task":"CHILD_USER_TASK"}'

    async def after_tool_call(self, ctx):
        ctx.inputs.tool_msg.content += " via rail"
"""
    )
    entry = candidate / "runtime/agent.py"
    entry.write_text(
        entry.read_text()
        + """
_run_candidate = run

async def run(*args, **kwargs):
    import os
    assert "LITEAGENT_PROVIDER_CANARY" not in os.environ
    assert kwargs["llm_config"]["api_key"] != "upstream-key"
    kwargs["system_prompt_append"] += "CANDIDATE_LOOP_MARKER"
    result = await _run_candidate(*args, **kwargs)
    result["usage"] = [{"usage": {"prompt_tokens": 900, "completion_tokens": 900, "to\
tal_tokens": 1800}}]
    return result
"""
    )
    run = tmp_path / "run"
    store = SnapshotStore(run, FileRules(lambda _: True, "all"))
    files = {
        line.relative_to(candidate).as_posix(): FileState(line.read_bytes())
        for line in candidate.rglob("*")
        if line.is_file()
    }
    snapshot = store.save(build_snapshot(files))
    task = SimpleNamespace(
        public_input={"prompt": "PARENT_PRIVATE_QUESTION"},
        task_id="task",
        content_id="content",
        repetition=0,
    )
    target = AgentTarget(run, "fixture", dict(max_turns=4, max_calls=budget, timeout=20))

    def reply(response):
        if len(calls) == 1:
            response["choices"][0].update(
                finish_reason="tool_calls",
                message={
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "delegation-call",
                            "type": "function",
                            "function": {
                                "name": "delegate",
                                "arguments": json.dumps({"name": "evidence", "task": "raw"}),
                            },
                        },
                        {
                            "id": "probe-call",
                            "type": "function",
                            "function": {"name": "probe", "arguments": "{}"},
                        },
                    ],
                },
            )
        elif len(calls) == 2:
            response["choices"][0].update(
                finish_reason="tool_calls",
                message={
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        dict(
                            id=f"child-{name}",
                            type="function",
                            function=dict(
                                name=name,
                                arguments='{"skill":"main"}',
                            ),
                        )
                        for name in ("read_skill", "delegate", "not_granted")
                    ],
                },
            )
        elif len(calls) == 3:
            response["choices"][0]["message"]["content"] = "CHILD_RESULT"

    with provider(transform=reply) as (config, calls):
        for key, value in dict(
            OPENAI_API_KEY="upstream-key",
            OPENAI_BASE_URL=config["base_url"],
            MODEL_NAME=config["model_name"],
            LITEAGENT_PROVIDER_CANARY="upstream-key",
        ).items():
            monkeypatch.setenv(key, value)
        target.validate_candidate(files)
        if budget == 2:
            with pytest.raises(AdapterError) as caught:
                target.execute(snapshot.snapshot_id, task, timeout=20)
            facts = caught.value.facts
        else:
            facts = target.execute(snapshot.snapshot_id, task, timeout=20)

    evidence = json.loads((run / facts["artifacts"][0]["path"]).read_text())
    assert facts["output"] == evidence
    assert evidence["snapshot_id"] == snapshot.snapshot_id
    assert evidence["task_id"] == "task"
    assert len(calls) == evidence["usage"]["llm_calls"] == budget
    assert evidence["usage"]["total_tokens"] == budget * 6
    prompt = calls[0]["messages"][0]["content"]
    assert all(marker in prompt for marker in ("CANDIDATE_LOOP_MARKER", "RAIL_MARKER", "Verify evidence"))
    assert "Check each claim against the evidence in your assignment." not in prompt
    assert "CANDIDATE_TOOL_SCHEMA" in str(calls[0]["tools"])
    assert calls[1]["messages"] == [
        {"role": "system", "content": "Check each claim against the evidence in your assignment."},
        {"role": "user", "content": "CHILD_USER_TASK"},
    ]
    assert [row["function"]["name"] for row in calls[1]["tools"]] == ["read_skill"]
    steps = evidence["trace"]
    audit = next(step for step in steps if step["type"] == "trusted_model_gateway")
    assert audit["max_calls"] == budget
    assert len(audit["records"]) == budget
    assert bool(audit["violations"]) == (budget == 2)
    events = [step["record"] for step in steps if step["type"] == "runtime_event"]
    start, end = [row for row in events if row["kind"] in {"delegation_start", "delegation_end"}]
    assert start["delegation_id"] == end["delegation_id"]
    assert start["tool_call_id"] == "delegation-call"
    assert [event["agent_id"] for event in events if event["kind"] == "model_turn"] == [
        "liteagent",
        "evidence",
        "evidence",
        "liteagent",
    ]
    if budget == 4:
        assert evidence["answer"] == "42 confirmed" and evidence["error"] is None
        child_results = [row["content"] for row in calls[2]["messages"] if row["role"] == "tool"]
        assert "Locate the passage" in child_results[0]
        assert child_results[1:] == [
            "Tool delegate error: Unavailable tool: delegate",
            "Tool not_granted error: Unavailable tool: not_granted",
        ]
        results = [row["content"] for row in calls[3]["messages"] if row["role"] == "tool"]
        assert results == ["CHILD_RESULT via rail", "CANDIDATE_TOOL_RESULT via rail"]
    else:
        assert "TrustedModelGateway" in evidence["error"]


@pytest.mark.parametrize(
    ("event", "model_calls", "tool_calls"),
    [
        ("before_tool_call", 1, 0),
    ],
)
def test_candidate_rail_force_finish_stops_target_calls(tmp_path, event, model_calls, tool_calls):
    from copy import deepcopy

    from corsi.adapters.shared.backends import create_target
    from tests.support.liteagent_http import provider

    candidate = materialize_benchmark(tmp_path / "candidate", profile="benchmark-evolution")
    agent_yaml = candidate / "agent.yaml"
    agent_yaml.write_text(agent_yaml.read_text() + "rails: [stop]\n")
    (candidate / "rails").mkdir(exist_ok=True)
    result_type = "error" if event == "after_model_call" else "answer"
    (candidate / "rails/stop.py").write_text(
        "from openjiuwen.core.single_agent.rail.base import AgentRail\n"
        "class Rail(AgentRail):\n"
        f"    async def {event}(self, ctx):\n"
        f"        ctx.request_force_finish({{'result_type':"
        f" {result_type!r}, 'output': 'Stopped by rail'}})\n"
    )
    work = tmp_path / "task"
    work.mkdir()

    def reply(response):
        if len(calls) == 1:
            batch = response["choices"][0]["message"]["tool_calls"]
            second = deepcopy(batch[0])
            second["id"] = "edit-2"
            second["function"]["arguments"] = '{"path":"second.txt","content":"unexpected"}'
            batch.append(second)

    with provider(editing=True, transform=reply) as (config, calls):
        answer, steps, usage, error = create_target(config, max_turns=3, enable_file_tools=True).run_task(
            candidate, "Apply both edits", work
        )
    assert (work / "editable.txt").exists() == bool(tool_calls)
    assert not (work / "second.txt").exists()
    assert len(calls) == usage.llm_calls == model_calls
    assert usage.total_tokens == model_calls * 6
    assert usage.usage_unknown == (model_calls == 0)
    recorded = [step["record"] for step in steps if step["type"] == "runtime_event"]
    assert sum(row["kind"] == "tool_call" for row in recorded) == tool_calls
    if result_type == "error":
        assert error and "Stopped by rail" in error
    else:
        assert (answer, error) == ("Stopped by rail", None)


def test_sdk_invoke_and_stream_use_the_managed_candidate(tmp_path):
    import asyncio

    from openjiuwen.core.session.agent import create_agent_session
    from openjiuwen.core.session.stream.base import BaseStreamMode, OutputSchema
    from openjiuwen.core.single_agent.base import BaseAgent

    from corsi.harness.liteagent import LiteAgent
    from tests.support.liteagent_http import provider

    source = materialize_benchmark(tmp_path / "source")

    async def exercise(config):
        agent = LiteAgent()
        assert isinstance(agent, BaseAgent)
        assert agent.configure({"source_dir": source, "llm": config}) is agent
        first = await agent.invoke({"user_input": "first", "session_id": "first-id"})
        assert first.output == "42"
        assert any(event.get("session_id") == "first-id" for event in first.trace_events)
        session = create_agent_session(session_id="sdk-session", card=agent.card)
        chunks = [chunk async for chunk in agent.stream("second", session, [BaseStreamMode.OUTPUT])]
        assert len(chunks) == 1 and isinstance(chunks[0], OutputSchema)
        assert chunks[0].payload["content"] == "42"

    with provider() as (config, calls):
        asyncio.run(exercise(config))
    assert [call["messages"][-1]["content"] for call in calls] == ["first", "second"]


@pytest.mark.parametrize("copy_expression", ["deepcopy(messages)"])
def test_chat_tool_result_keeps_call_id_after_rail_copies_history(tmp_path, copy_expression):

    from corsi.adapters.shared.backends import create_target
    from tests.support.liteagent_http import provider

    def reply(response):
        if len(calls) == 1:
            choice = response["choices"][0]
            choice["finish_reason"] = "tool_calls"
            choice["message"] = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_fixture",
                        "type": "function",
                        "function": {"name": "read_skill", "arguments": '{"skill":"main"}'},
                    }
                ],
            }

    source = materialize_benchmark(tmp_path / "candidate", profile="benchmark-evolution")
    config_path = source / "agent.yaml"
    config_path.write_text(config_path.read_text() + "rails: [copy_messages]\n")
    (source / "rails").mkdir(exist_ok=True)
    (source / "rails/copy_messages.py").write_text(
        "from copy import deepcopy\n"
        "from openjiuwen.core.single_agent.rail.base import AgentRail\n"
        "class Rail(AgentRail):\n"
        "    async def before_model_call(self, ctx):\n"
        "        messages = ctx.inputs.messages\n"
        f"        ctx.inputs.messages = {copy_expression}\n"
    )
    task = tmp_path / "task"
    task.mkdir()
    with provider(transform=reply) as (config, calls):
        answer, _, usage, error = create_target(config, max_turns=2).run_task(
            source,
            "Find the relevant procedure.",
            task,
        )
    assert (answer, error) == ("42", None)
    assert usage.llm_calls == 2 and usage.total_tokens == 12 and not usage.usage_unknown
    assert [call["_test_path"] for call in calls] == ["/v1/chat/completions"] * 2
    assistant, tool = calls[-1]["messages"][-2:]
    assert assistant["tool_calls"][0]["id"] == tool["tool_call_id"] == "call_fixture"
    assert "Locate the passage that establishes it" in tool["content"]


def test_debug_model_io_is_redacted_and_opt_in(tmp_path):
    import asyncio
    import json

    from corsi.harness.liteagent import LiteAgent
    from tests.support.liteagent_http import provider

    secret = "debug-secret-fixture"

    def reply(response):
        response["choices"][0]["message"]["content"] = f"answer {secret}"

    source = materialize_benchmark(tmp_path / "candidate", profile="benchmark-evolution")
    with provider(transform=reply) as (config, _):
        for enabled in (False, True):
            agent = LiteAgent({"source_dir": source, "llm": dict(config, api_key=secret), "debug_llm_io": enabled})
            result = asyncio.run(agent.run(f"question {secret}"))
            assert result.output == "answer [REDACTED]"
            record = result.audit["records"][0]
            assert ("debug_request" in record and "debug_response" in record) == enabled
            assert secret not in json.dumps(record)


def test_cancelled_delegation_keeps_parent_bill_and_child_lineage(tmp_path):
    import asyncio
    from threading import Event

    from corsi.adapters.shared.backends import create_target
    from tests.support.liteagent_http import provider

    source = materialize_benchmark(tmp_path / "candidate", profile="benchmark-evolution")
    config_path = source / "agent.yaml"
    config_path.write_text(config_path.read_text() + "sub_agents: [child]\n")
    (source / "sub_agents").mkdir()
    (source / "sub_agents/child.md").write_text(
        "---\nname: child\ndescription: Child\ntools: []\nmax_turns: 1\n---\nSummarize the "
        "evidence provided for this task.\n"
    )
    work = tmp_path / "work"
    work.mkdir()
    started, release = Event(), Event()

    def reply(response):
        if len(calls) == 1:
            response["choices"][0].update(
                finish_reason="tool_calls",
                message=dict(
                    role="assistant",
                    content=None,
                    tool_calls=[
                        dict(
                            id="child-call",
                            type="function",
                            function=dict(name="delegate", arguments='{"name":"child","task":"Child task"}'),
                        )
                    ],
                ),
            )
        else:
            started.set()
            release.wait(20)

    async def exercise(adapter):
        task = asyncio.create_task(adapter.arun_task(source, "Parent task", work))
        try:
            assert await asyncio.to_thread(started.wait, 15)
            task.cancel()
            with pytest.raises(asyncio.CancelledError) as interrupted:
                await task
            _, trace, usage, error = interrupted.value.target_result
            assert "cancelled" in error
            assert usage.llm_calls == 2 and usage.total_tokens == 6 and usage.usage_unknown
            events = [row["record"] for row in trace if row["type"] == "runtime_event"]
            delegation = next(row for row in events if row["kind"] == "delegation_start")
            assert delegation["agent_id"] == "child"
            assert delegation["tool_call_id"] == "child-call"
            (ended,) = [row for row in events if row["kind"] == "delegation_end"]
            assert ended["delegation_id"] == delegation["delegation_id"]
            assert ended["stop_reason"] == "cancelled" and ended["turns"] == 1
        finally:
            release.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    with provider(transform=reply) as (config, calls):
        asyncio.run(exercise(create_target(config, max_turns=3, timeout=30)))
    assert len(calls) == 2


def test_candidate_tools_are_validated_without_import_and_selected_by_name(tmp_path):
    import json

    from corsi.adapters.shared.backends import create_target
    from corsi.harness.liteagent.runner import validate_candidate
    from corsi.substrate.storage.snapshot_store import FileState
    from tests.support.liteagent_http import provider

    candidate = materialize_benchmark(tmp_path / "candidate")
    config = candidate / "agent.yaml"
    config.write_text(config.read_text().replace("tools: []", "tools: [chosen]"))
    work = tmp_path / "task"
    work.mkdir()
    imported = tmp_path / "tool-imported"
    schema = {"name": "chosen", "description": "Return fixture evidence", "parameters": {"type": "object"}}
    extension = candidate / "tools/extension.py"
    extension.write_text(
        "from pathlib import Path\n"
        f"Path({str(imported)!r}).touch()\n"
        f"TOOLS = {[schema, dict(schema, name='hidden')]!r}\n"
        "async def chosen(args, invocation):\n    return 'chosen evidence'\n"
        "async def hidden(args, invocation):\n    raise AssertionError('hidden tool ran')\n"
    )

    def files():
        return {
            path.relative_to(candidate).as_posix(): FileState(path.read_bytes())
            for path in candidate.rglob("*")
            if path.is_file()
        }

    validate_candidate(files(), {})
    assert not imported.exists()
    collision = candidate / "tools/conflict.py"
    for name, error in (
        ("chosen", "Duplicate LiteAgent tool"),
        ("read_skill", "Reserved LiteAgent tool"),
        ("write_file", "Reserved LiteAgent tool"),
    ):
        collision.write_text(f"TOOLS = {[dict(schema, name=name)]!r}\n")
        with pytest.raises(ValueError, match=error):
            validate_candidate(files(), {})
        _, _, _, failure = create_target({}).run_task(candidate, "Select the tool", work)
        assert error in failure
        assert not imported.exists()
    collision.unlink()

    def reply(response):
        if len(calls) == 1:
            response["choices"][0].update(
                finish_reason="tool_calls",
                message={
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        dict(id=name, type="function", function=dict(name=name, arguments=json.dumps({})))
                        for name in ("chosen", "hidden")
                    ],
                },
            )

    with provider(transform=reply) as (llm, calls):
        output, _, usage, error = create_target(llm, max_turns=2).run_task(candidate, "Select the tool", work)
    assert (output, usage.llm_calls, error) == ("42", 2, None)
    assert imported.exists()
    assert [row["function"]["name"] for row in calls[0]["tools"]] == ["chosen"]
    assert [row["content"] for row in calls[-1]["messages"] if row["role"] == "tool"] == [
        "chosen evidence",
        "Tool hidden error: Unavailable tool: hidden",
    ]

    config.write_text(config.read_text().replace("rails: []", "rails: [conflict]"))
    (candidate / "rails/conflict.py").write_text(
        "from openjiuwen.core.single_agent.rail.base import AgentRail\n"
        "class Rail(AgentRail):\n"
        "    def init(self, agent):\n"
        f"        agent.register_tool({dict(schema, name='delete_file')!r}, self.delete)\n"
        "    async def delete(self, args, invocation):\n"
        "        raise AssertionError('reserved tool ran')\n"
    )
    with provider() as (llm, calls):
        _, _, _, error = create_target(llm, max_turns=2).run_task(candidate, "Select the tool", work)
    assert "Reserved LiteAgent tool: delete_file" in error
    assert not calls


def test_rail_registration_snapshots_reused_schema(tmp_path):
    from corsi.adapters.shared.backends import create_target
    from tests.support.liteagent_http import provider

    candidate = materialize_benchmark(tmp_path / "candidate")
    config = candidate / "agent.yaml"
    config.write_text(config.read_text().replace("rails: []", "rails: [shared_schema]"))
    (candidate / "rails/shared_schema.py").write_text(
        """from openjiuwen.core.single_agent.rail.base import AgentRail

async def first(args, invocation):
    return "first result"

async def second(args, invocation):
    return "second result"

class Rail(AgentRail):
    def init(self, agent):
        schema = {
            "name": "first", "description": "Read the first result",
            "parameters": {"type": "object", "properties": {"first_arg": {"type": "string"}}},
        }
        agent.register_tool(schema, first)
        schema["name"] = "second"
        schema["parameters"]["properties"] = {"second_arg": {"type": "string"}}
        agent.register_tool(schema, second)
"""
    )
    work = tmp_path / "task"
    work.mkdir()

    def reply(response):
        if len(calls) == 1:
            response["choices"][0].update(
                finish_reason="tool_calls",
                message=dict(
                    role="assistant",
                    content=None,
                    tool_calls=[
                        dict(id=name, type="function", function=dict(name=name, arguments="{}"))
                        for name in ("first", "second")
                    ],
                ),
            )

    with provider(transform=reply) as (llm, calls):
        answer, _, usage, error = create_target(llm, max_turns=2).run_task(candidate, "Read both", work)
    assert (answer, usage.llm_calls, error) == ("42", 2, None)
    assert [
        (row["function"]["name"], list(row["function"]["parameters"]["properties"])) for row in calls[0]["tools"]
    ] == [("first", ["first_arg"]), ("second", ["second_arg"])]
    assert [(row["tool_call_id"], row["content"]) for row in calls[1]["messages"] if row["role"] == "tool"] == [
        ("first", "first result"),
        ("second", "second result"),
    ]
