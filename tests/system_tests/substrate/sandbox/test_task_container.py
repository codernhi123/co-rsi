# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real isolated Target containers with local HTTP, no external models."""

import asyncio
import base64
import json
import os
import posixpath
import shlex
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest

from corsi.harness.liteagent import materialize_benchmark
from corsi.harness.liteagent.runner import LiteAgentAdapter
from corsi.substrate.sandbox.docker_api import DockerAPI
from tests.support.container_resources import address, assert_clean
from tests.support.liteagent_http import provider
from tests.system_tests.substrate.sandbox.broker_experiment import experiment_broker_scene as experiment_broker_fixture

__all__ = ["experiment_broker_fixture"]

request = DockerAPI().request


pytestmark = pytest.mark.skipif(
    not os.environ.get("CORSI_TASK_IMAGE"),
    reason="Select a built task image and mount Docker socket",
)


pytestmark = [pytestmark, pytest.mark.usefixtures("experiment_broker_scene"), pytest.mark.live_env]


def test_target_client_timeout_settles_late_provider_usage_without_accepting_answer(tmp_path):
    source = materialize_benchmark(tmp_path / "source", profile="benchmark-initial")
    # Independent HTTP client times out while the trusted proxy is still billing.
    (source / "runtime/agent.py").write_text(
        """import json, urllib.request
async def run(llm_config, **kwargs):
    body = json.dumps(dict(messages=[dict(role='user',content='42')])).encode()
    request = urllib.request.Request(llm_config['base_url']+'/chat/completions', body,
        {'Content-Type':'application/json','Authorization':'Bearer '+llm_config['api_key']})
    urllib.request.urlopen(request, timeout=.1).read()
""",
        encoding="utf-8",
    )

    def delay(response):
        time.sleep(2)

    with provider(host="0.0.0.0", transform=delay) as (config, calls):
        target = LiteAgentAdapter(
            dict(address(config), model_api="chat_completions"),
            max_turns=10,
            timeout=4,
            container_image=os.environ["CORSI_TASK_IMAGE"],
            enable_file_tools=True,
            model_only_network=True,
            trusted_model_gateway=True,
            upstream_stream=True,
        )
        output, trace, usage, error = target.run_task(source, "Return only 42.", tmp_path)
    assert error and output == ""  # The late provider answer cannot rescue a timed-out Task.
    assert len(calls) == usage.llm_calls == 1 and not usage.usage_unknown
    audit = next(row for row in trace if row.get("type") == "trusted_model_gateway")
    assert all(row["error"] is None and row["usage"] for row in audit["records"])
    assert_owned_removed(trace)


def containers():
    rows = []
    for path in Path(os.environ["CORSI_TEST_BROKER_STATE"]).glob("*.json"):
        record = json.loads(path.read_text())
        if record["cleanup_confirmed"]:
            continue
        name = record["resources"].get("task")
        if name:
            rows.append(json.loads(request("GET", f"/containers/{name}/json")))
    return rows


def assert_owned_removed(trace):
    row = next(row for row in trace if row.get("type") == "task_container")
    for role, name in row["resources"].items():
        path = f"/networks/{name}" if role == "network" else f"/containers/{name}/json"
        with pytest.raises(RuntimeError, match="HTTP 404"):
            request("GET", path)


def test_streamed_upstream_retains_isolated_task_contract(tmp_path):
    source = materialize_benchmark(tmp_path / "stream-source", profile="benchmark-evolution")
    with provider(host="0.0.0.0") as (llm, requests):
        config = dict(address(llm), model_api="chat_completions")
        adapter = LiteAgentAdapter(
            config,
            max_turns=2,
            timeout=60,
            container_image=os.environ["CORSI_TASK_IMAGE"],
            enable_file_tools=True,
            model_only_network=True,
            trusted_model_gateway=True,
            upstream_stream=True,
        )
        output, steps, usage, error = adapter.run_task(source, "Return only 42", tmp_path)
        assert error is None and output == "42" and not usage.usage_unknown
        assert usage.llm_calls == 1 and usage.total_tokens == 6
        assert requests[0]["stream"] and requests[0]["stream_options"]["include_usage"]
        audit = next(s for s in steps if s["type"] == "trusted_model_gateway")
        assert audit["records"][0]["response_mode"] == "sse"
    assert_owned_removed(steps)


@pytest.mark.parametrize("profile", ["benchmark-initial", "benchmark-evolution"])
def test_native_shell_isolated_from_parent_and_metered(tmp_path, profile):
    (tmp_path / "private-answer").write_text("PRIVATE_CANARY")
    source = materialize_benchmark(tmp_path / "source", profile=profile)
    if profile == "benchmark-evolution":
        (source / "skills/main/SKILL.md").write_text(
            "---\nname: main\ndescription: Supplied evidence procedure\n---\nEVOLVED_CONTAINER_SKILL\n"
        )
    private_file = shlex.quote(str(tmp_path / "private-answer"))
    command = (
        f"test ! -e {private_file} && test ! -S /var/run/docker.sock && test ! -e /run/secrets/model.env && printf 42"
    )
    inspected = []

    def inspect(response):
        active = containers()
        assert len(active) == 1 and active[0]["Mounts"] == []
        details = json.loads(request("GET", posixpath.join("/containers", active[0]["Id"], "json")))
        assert len(details["NetworkSettings"]["Networks"]) == 1
        network = next(iter(details["NetworkSettings"]["Networks"]))
        assert json.loads(request("GET", posixpath.join("/networks", network)))["Internal"] is True
        inspected.append(active[0]["Id"])
        if profile == "benchmark-evolution" and len(calls) == 1:
            response["choices"][0].update(
                finish_reason="tool_calls",
                message={
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "skill",
                            "type": "function",
                            "function": {"name": "read_skill", "arguments": '{"skill":"main"}'},
                        },
                    ],
                },
            )
        elif profile == "benchmark-evolution" and len(calls) == 2:
            response["choices"][0].update(
                finish_reason="tool_calls",
                message={
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "shell",
                            "type": "function",
                            "function": {"name": "shell", "arguments": json.dumps({"command": command})},
                        },
                    ],
                },
            )

    with provider(host="0.0.0.0", shell_command=command, transform=inspect) as (config, calls):
        target = LiteAgentAdapter(
            address(config),
            max_turns=10,
            timeout=30,
            container_image=os.environ["CORSI_TASK_IMAGE"],
            enable_file_tools=True,
            model_only_network=True,
        )
        output, trace, usage, error = target.run_task(source, "Return only 42.", tmp_path)
    assert error is None and output == "42"
    expected_calls = 3 if profile == "benchmark-evolution" else 2
    assert len(calls) == usage.llm_calls == expected_calls and not usage.usage_unknown
    assert all(call["reasoning_effort"] == "high" and call["max_tokens"] == 16384 for call in calls)
    assert inspected
    if profile == "benchmark-evolution":
        assert "EVOLVED_CONTAINER_SKILL" not in str(calls[0]["messages"])
        assert any(
            message["role"] == "tool" and message["content"] == "EVOLVED_CONTAINER_SKILL"
            for message in calls[1]["messages"]
        )
    assert_clean()
    isolation = next(row for row in trace if row.get("type") == "task_container")
    assert isolation["mounts"] == 0 and isolation["removed"] is True and isolation["model_only_network"] is True
    assert {tool["function"]["name"] for tool in calls[0]["tools"]} == {
        "shell",
        "list_files",
        "read_file",
        "write_file",
        "delete_file",
        "read_skill",
    }
    tools = []
    for row in trace:
        if row.get("type") != "message":
            continue
        message = row["message"]
        if message.get("role") == "tool" and message.get("tool_call_id") != "skill":
            tools.append(json.loads(message["content"]))
    assert len(tools) == 1 and tools[0]["exit_code"] == 0 and tools[0]["output"] == "42"


@pytest.mark.parametrize("cancel", [False, True])
def test_timeout_and_cancel_remove_daemon_owned_task(tmp_path, cancel):
    source = materialize_benchmark(tmp_path / "source", profile="benchmark-initial")
    seen, release = threading.Event(), threading.Event()

    def block(response):
        seen.set()
        release.wait(30)

    with provider(host="0.0.0.0", transform=block) as (config, _):
        target = LiteAgentAdapter(
            address(config),
            max_turns=10,
            timeout=30 if cancel else 3,
            container_image=os.environ["CORSI_TASK_IMAGE"],
            enable_file_tools=True,
            model_only_network=True,
        )

        async def exercise():
            task = asyncio.create_task(target.arun_task(source, "Return 42.", tmp_path))
            try:
                if cancel:
                    assert await asyncio.to_thread(seen.wait, 20)
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError) as caught:
                        await task
                    answer, steps, usage, error = caught.value.target_result
                    assert answer == "" and "cancelled" in error
                    assert usage.llm_calls == 1 and usage.usage_unknown
                    assert any(row.get("record", {}).get("kind") == "model_turn" for row in steps)
                    assert any(row["type"] == "trusted_model_gateway" for row in steps)
                else:
                    _, _, usage, error = await task
                    assert error is not None
                    # Startup can consume the short deadline. A trusted empty
                    # gateway audit proves zero calls; it is not missing usage.
                    assert usage.usage_unknown or usage.llm_calls == 0
            finally:
                release.set()
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

        asyncio.run(exercise())
    assert_clean()


def test_file_tools_and_non_model_egress_denied(tmp_path):
    source = materialize_benchmark(tmp_path / "source", profile="benchmark-initial")
    script = (
        "import urllib.request, urllib.error\n"
        "try:\n"
        "    urllib.request.urlopen('http://example.com', timeout=3)\n"
        "    raise RuntimeError('Unexpected egress')\n"
        "except (urllib.error.URLError, TimeoutError):\n"
        "    pass\n"
        "print('42')"
    )
    command = f"python -c {shlex.quote(script)}"

    def reply(response):
        done = sum(message["role"] == "tool" for message in calls[-1]["messages"])
        steps = [
            ("write_file", {"path": "scratch.txt", "content": "42"}),
            ("read_file", {"path": "scratch.txt"}),
            ("shell", {"command": command}),
        ]
        if done < len(steps):
            name, arguments = steps[done]
            response["choices"][0].update(
                finish_reason="tool_calls",
                message=dict(
                    role="assistant",
                    content=None,
                    tool_calls=[
                        dict(
                            id=f"step-{done}",
                            type="function",
                            function=dict(name=name, arguments=json.dumps(arguments)),
                        )
                    ],
                ),
            )

    with provider(host="0.0.0.0", transform=reply) as (config, calls):
        output, trace, usage, error = LiteAgentAdapter(
            address(config),
            max_turns=10,
            timeout=30,
            container_image=os.environ["CORSI_TASK_IMAGE"],
            enable_file_tools=True,
            model_only_network=True,
        ).run_task(source, "Return only 42.", tmp_path)
    assert error is None and output == "42" and usage.llm_calls == 4 and not usage.usage_unknown
    assert not (tmp_path / "scratch.txt").exists()
    tools = [
        row["message"]["content"]
        for row in trace
        if row.get("type") == "message" and row["message"].get("role") == "tool"
    ]
    assert tools[1] == "42" and json.loads(tools[2])["exit_code"] == 0
    assert_clean()


def test_supervisor_sigterm_reaps_task_proxy_and_network(tmp_path, monkeypatch):
    from corsi.adapters.shared.experiment_broker import ExperimentBroker
    from tests.support.container_timeout import assert_outer_timeout_cleanup

    receipt = assert_outer_timeout_cleanup(
        tmp_path, monkeypatch, broker_type=ExperimentBroker, image=os.environ["CORSI_TASK_IMAGE"]
    )
    assert b"interrupted-task-started" in base64.b64decode(receipt["interrupted_task_logs"])


@pytest.mark.parametrize("max_calls", [2, 3])
def test_delegation_uses_same_trusted_physical_budget(tmp_path, max_calls):
    source = materialize_benchmark(tmp_path / "source", profile="benchmark-evolution")
    agent_yaml = source / "agent.yaml"
    agent_yaml.write_text(agent_yaml.read_text() + "sub_agents: [review]\n")
    (source / "sub_agents").mkdir()
    (source / "sub_agents/review.md").write_text(
        "---\nname: review\ndescription: Review evidence\ntools: []\nmax_turns: 1\n---\n"
        "Review the evidence included in this assignment.\n"
    )

    def reply(response):
        if len(calls) == 1:
            response["choices"][0].update(
                finish_reason="tool_calls",
                message=dict(
                    role="assistant",
                    content=None,
                    tool_calls=[
                        dict(
                            id="review-call",
                            type="function",
                            function=dict(name="delegate", arguments='{"name":"review","task":"Check the evidence"}'),
                        )
                    ],
                ),
            )

    with provider(host="0.0.0.0", transform=reply) as (config, calls):
        output, trace, usage, error = LiteAgentAdapter(
            dict(address(config), model_api="chat_completions"),
            max_turns=3,
            max_calls=max_calls,
            timeout=30,
            container_image=os.environ["CORSI_TASK_IMAGE"],
            model_only_network=True,
            trusted_model_gateway=True,
        ).run_task(source, "Evaluate the result", tmp_path)
    assert usage.llm_calls == len(calls) == max_calls
    assert calls[1]["messages"] == [
        {"role": "system", "content": "Review the evidence included in this assignment."},
        {"role": "user", "content": "Check the evidence"},
    ]
    audit = next(row for row in trace if row["type"] == "trusted_model_gateway")
    assert len(audit["records"]) == max_calls
    if max_calls == 3:
        assert (output, error) == ("42", None)
        assert usage.total_tokens == 18 and not usage.usage_unknown
        events = [row["record"] for row in trace if row["type"] == "runtime_event"]
        joined = [row for row in events if row.get("delegation_id")]
        assert {row["delegation_id"] for row in joined} == {
            next(row["delegation_id"] for row in joined if row["kind"] == "delegation_start")
        }
    else:
        assert error
    assert_owned_removed(trace)


def test_web_fetch_reaches_only_authorized_service_without_extra_model_call(tmp_path, experiment_broker_scene):
    source = materialize_benchmark(tmp_path / "source", profile="benchmark-evolution")
    agent = source / "agent.yaml"
    agent.write_text(agent.read_text().replace("tools: [shell]", "tools: [web_fetch]"))
    documents = []

    def reply(response):
        if len(calls) == 1:
            response["choices"][0].update(
                finish_reason="tool_calls",
                message=dict(
                    role="assistant",
                    content=None,
                    tool_calls=[
                        dict(
                            id="browse-call",
                            type="function",
                            function=dict(name="web_fetch", arguments='{"url":"https://fixture.invalid"}'),
                        )
                    ],
                ),
            )

    with provider(host="0.0.0.0", transform=reply, document_requests=documents) as (config, calls):
        routed = dict(address(config), model_api="auto")
        policy = experiment_broker_scene.gateways[config["model_name"]]
        base = urlsplit(routed["base_url"])
        fetch_url = urlunsplit(
            (base.scheme, base.netloc, posixpath.join(base.path, "document"), base.query, base.fragment)
        )
        policy["web"] = dict(fetch_url=fetch_url, api_key="document-fixture-key")
        runtime = source / "runtime/agent.py"
        with runtime.open("a") as stream:
            stream.write(f"""
import socket
_original_run = run

async def run(*args, **kwargs):
    for address in [{(base.hostname, base.port)!r}, ("model-egress", 18081)]:
        try:
            with socket.create_connection(address, timeout=1):
                raise AssertionError("candidate obtained an unauthorized connection")
        except OSError:
            pass
    return await _original_run(*args, **kwargs)
""")

        output, trace, usage, error = LiteAgentAdapter(
            routed,
            max_turns=2,
            max_calls=2,
            timeout=30,
            container_image=os.environ["CORSI_TASK_IMAGE"],
            model_only_network=True,
        ).run_task(source, "Find evidence", tmp_path)
    assert (output, error, usage.llm_calls, usage.total_tokens) == ("42", None, 2, 12), (trace, calls, documents)
    assert [call["_test_path"] for call in calls] == [
        "/v1/chat/completions",
        "/v1/chat/completions",
    ]
    assert "Retrieved page evidence" in str(calls[1]["messages"])
    audit = next(row for row in trace if row["type"] == "trusted_model_gateway")
    assert [row["role"] for row in audit["records"]] == ["primary", "primary"]
    assert len(documents) == 1 and documents[0][1] == "Bearer document-fixture-key"
    assert "document-fixture-key" not in json.dumps(trace)
    assert_clean()
