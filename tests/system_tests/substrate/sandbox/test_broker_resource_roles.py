# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Inspect a real Task container and verify paid requests at a local provider."""

import asyncio
import base64
import json
import os
import time
from types import SimpleNamespace

import pytest

from corsi.adapters.shared import broker_task
from corsi.adapters.shared.experiment_broker import ExperimentBroker
from corsi.application.broker_environment import gateway_policy
from corsi.substrate.sandbox.audit import decode_audit, role_usage
from corsi.substrate.sandbox.client import BrokerClient
from tests.support.container_resources import address
from tests.support.liteagent_http import provider
from tests.support.sandbox_broker import SECRET, service

pytestmark = [
    pytest.mark.skipif(not os.environ.get("CORSI_TASK_IMAGE"), reason="Select a local Python Task image"),
    pytest.mark.live_env,
]

TASK_REQUEST = """
import concurrent.futures, json, urllib.error, urllib.request

def run(role, routed=False, expected_error=None, temperature=None):
    body = {"messages": [{"role": "user", "content": "Count"}]}
    if temperature is not None:
        body.update(temperature=temperature, model="candidate-injected-model")
    payload = json.dumps(body).encode()
    prefix = "/roles/" + role if routed else ""
    headers = {"Content-Type": "application/json", "Authorization": "Bearer task-local-placeholder"}
    if not routed and role is not None:
        headers["X-Corsi-Model-Role"] = role
    request = urllib.request.Request(
        "http://model-egress:8080" + prefix + "/v1/chat/completions", payload, headers,
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as failure:
        if expected_error is not None:
            error = json.load(failure)["error"]
            assert (error["type"], error.get("model_role")) == expected_error
        return failure.code
"""

TASK = (
    TASK_REQUEST
    + """
first = [run("proposer", routed=True), run("researcher")]
with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
    last = sorted(pool.map(run, ["proposer", "researcher"]))
print(json.dumps({"first": first, "last": last}), flush=True)
"""
)


def test_actual_task_resources_roles_shared_last_call_and_unknown_usage(tmp_path, monkeypatch):
    image = os.environ["CORSI_TASK_IMAGE"]
    roles = {
        "proposer": dict(reasoning_effort="low", max_tokens=16, model_request_timeout=2),
        "researcher": dict(reasoning_effort="high", max_tokens=32, model_request_timeout=3),
    }
    resources = dict(memory_mib=96, pids=48, cpus=0.5)
    options = dict(
        container_image=image,
        backend="liteagent",
        max_turns=3,
        max_calls=3,
        model_request_timeout=4,
        gateway_binding="optimize",
        model_roles=roles,
        container_resources=resources,
        max_tokens=64,
    )
    responses = []

    def omit_last_usage(response):
        responses.append(response)
        if len(responses) == 3:
            response.pop("usage")

    with provider(host="0.0.0.0", transform=omit_last_usage) as (origin, calls):
        llm = address(origin)
        monkeypatch.setenv("OPENAI_API_KEY", llm["api_key"])
        monkeypatch.setenv("OPENAI_BASE_URL", llm["base_url"])
        monkeypatch.setenv("MODEL_NAME", llm["model_name"])
        policy = gateway_policy([(options, None)])
        broker = ExperimentBroker(tmp_path / "broker", SECRET, policy["gateways"], [image])
        scope = dict(run_id="b4-resource-test", execution_id="actual-task")
        with service(broker) as url:
            client = BrokerClient(url, SECRET)
            task = dict(
                config=dict(model_name=llm["model_name"], max_tokens=64),
                backend="liteagent",
                max_turns=3,
                max_calls=3,
            )
            request = dict(
                **scope,
                task_id="task",
                profile="container",
                deadline=time.time() + 40,
                image=image,
                gateway_ref="optimize",
                argv=["/opt/corsi-env/bin/python", "-u", "-c", TASK],
                files={"corsi-task-request.json": base64.b64encode(json.dumps(task).encode()).decode()},
                result_paths=[],
                container_resources=resources,
                model_request_timeout=4,
                model_roles=roles,
            )
            try:
                ready = client.call("create", request)
                assert ready["container_resources"] == resources
                host = broker.engine.json("GET", f"/containers/{ready['resources']['task']}/json")["HostConfig"]
                assert (host["Memory"], host["NanoCpus"], host["PidsLimit"]) == (96 * 1024**2, 500_000_000, 48)
                terminal = client.execute(request)
            finally:
                client.call("delete", scope)

        assert len(calls) == 3
        assert [row["model"] for row in calls] == [llm["model_name"]] * 3
        assert [row["reasoning_effort"] for row in calls[:2]] == ["low", "high"]
        assert [row["max_tokens"] for row in calls[:2]] == [16, 32]
        audit = decode_audit(terminal)
        assert len(audit["records"]) == 3 and audit["budget_exhausted"] is True
        assert [row["model_role"] for row in audit["records"][:2]] == ["proposer", "researcher"]
        assert [row["request_policy"]["model_request_timeout"] for row in audit["records"][:2]] == [2, 3]
        assert audit["records"][-1]["usage"] is None
        roles = role_usage(audit["records"])
        assert sum(row["call_count"] for row in roles.values()) == 3
        assert not roles[audit["records"][-1]["model_role"]]["complete"]
        assert terminal["cleanup_confirmed"]


@pytest.mark.parametrize("shared_exhausted", [False, True])
def test_broker_edit_receipt_after_role_budget_rejection(tmp_path, monkeypatch, shared_exhausted):
    image = os.environ["CORSI_TASK_IMAGE"]
    roles = {"proposer": {"max_calls": 1}, "researcher": {}}
    # Use a deterministic Task program, while exercising the real request,
    # Broker audit, receipt decoder, usage accounting and workspace restore.
    script = (
        TASK_REQUEST
        + """
from pathlib import Path

assert run("proposer", routed=True) == 200
assert run("proposer", routed=True, expected_error=("model_role_call_budget", "proposer")) == 429
assert run("researcher") == 200
"""
    )
    if shared_exhausted:
        script += """
assert run("researcher") == 200
assert run("researcher", expected_error=("model_call_budget", None)) == 429
"""
    script += """
workspace = Path("/tmp/task/workspace")
workspace.mkdir(exist_ok=True)
(workspace / "note.txt").write_text("edited")
print(json.dumps({"output": "research complete", "steps": [], "error": None}), flush=True)
raise SystemExit(0)
"""
    monkeypatch.setattr(broker_task, "TASK_BOOTSTRAP", script)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    note = workspace / "note.txt"
    note.write_text("original")
    with provider(host="0.0.0.0") as (origin, calls):
        llm = address(origin)
        gateway = dict(llm=llm, max_calls=3, timeout=5, model_roles=roles)
        broker = ExperimentBroker(tmp_path / "broker", SECRET, {"fixture": gateway}, [image])
        adapter = SimpleNamespace(
            name="liteagent",
            container_image=image,
            llm_config=llm,
            timeout=25,
            max_turns=3,
            max_calls=3,
            upstream_stream=False,
            broker_options=dict(gateway_binding="fixture", model_roles=roles),
        )
        with service(broker) as url:
            client = broker_task.ExperimentClient(url, SECRET)
            monkeypatch.setattr(broker_task, "client_from_environment", lambda: client)
            output, trace, usage, error = asyncio.run(
                broker_task.run_task(adapter, workspace, "Edit note.txt", worker_operation="edit")
            )
    expected_calls = 3 if shared_exhausted else 2
    assert len(calls) == usage.llm_calls == expected_calls
    audit = next(row for row in trace if row["type"] == "trusted_model_gateway")
    assert audit["violations"] == []
    if shared_exhausted:
        assert audit["budget_exhausted"] is True
        assert error == "Model call budget exhausted" and output == ""
        assert note.read_text() == "original"
    else:
        assert (output, error, note.read_text()) == ("research complete", None, "edited")
        assert "budget_exhausted" not in audit
    assert audit["role_budget_rejections"] == {"proposer": dict(reason="model_role_call_budget", count=1)}


@pytest.mark.parametrize("alternate_model", ["local-test", "research-alt"])
def test_task_routes_distinct_role_credentials_and_meters_last_call(tmp_path, monkeypatch, alternate_model):
    from corsi.report.usage import explain
    from corsi.substrate.metering.llm_meter import CallContext, UsageMeter, UsageRecorder
    from corsi.substrate.sandbox.audit import aggregate_usage
    from corsi.substrate.sandbox.payload import stdout_bytes
    from corsi.substrate.storage.archive import Archive
    from tests.support.container_resources import assert_removed

    image = os.environ["CORSI_TASK_IMAGE"]
    script = (
        TASK_REQUEST
        + """
import os

assert os.environ["OPENAI_API_KEY"] == "task-local-placeholder"
assert "@primary" not in repr(os.environ) and "@research" not in repr(os.environ)
assert run(None, temperature=1.75) == 200
assert run("proposer", routed=True, temperature=1.75) == 200
assert run("researcher", temperature=1.75) == 200
with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
    calls = {role: pool.submit(run, role, temperature=1.75,
                              expected_error=("model_call_budget", None))
             for role in ("proposer", "researcher")}
    print(json.dumps({role: future.result() for role, future in calls.items()}), flush=True)
"""
    )
    main_auth, research_auth = [], []
    roles = {
        "proposer": dict(temperature=0.2, max_tokens=16),
        "researcher": dict(upstream="research", temperature=0.8, max_tokens=32),
    }
    with (
        provider(host="0.0.0.0", observe_headers=lambda h: main_auth.append(h["Authorization"])) as (main, main_calls),
        provider(host="0.0.0.0", observe_headers=lambda h: research_auth.append(h["Authorization"])) as (
            research,
            research_calls,
        ),
    ):
        for key, value in dict(
            OPENAI_BASE_URL=address(main)["base_url"],
            OPENAI_API_KEY="test@primary",
            MODEL_NAME="local-test",
            RESEARCH_URL=address(research)["base_url"],
            RESEARCH_KEY="test@research",
            RESEARCH_MODEL=alternate_model,
            CORSI_BROKER_ROLE_UPSTREAMS=json.dumps(
                {
                    "research": dict(
                        model_env="RESEARCH_MODEL",
                        api_key_env="RESEARCH_KEY",
                        base_url_env="RESEARCH_URL",
                    )
                }
            ),
        ).items():
            monkeypatch.setenv(key, value)
        options = dict(container_image=image, gateway_binding="optimize", max_calls=4, model_roles=roles)
        policy = gateway_policy([(options, None)])
        broker = ExperimentBroker(tmp_path / "broker", SECRET, policy["gateways"], [image])
        with service(broker) as url:
            client = BrokerClient(url, SECRET)
            health = json.dumps(client.health())
            assert "test@research" not in health and "test@primary" not in health
            request = dict(
                run_id="r7",
                execution_id="two-routes",
                task_id="sample",
                profile="container",
                deadline=time.time() + 40,
                image=image,
                gateway_ref="optimize",
                argv=["/opt/corsi-env/bin/python", "-u", "-c", script],
                files={},
                result_paths=[],
                max_calls=4,
                model_roles=roles,
            )
            result = client.execute(request)

    assert result["cleanup_confirmed"]
    assert_removed(broker.engine, result["resources"])
    assert result["result"]["exit_code"] == 0
    winners = json.loads(stdout_bytes(base64.b64decode(result["result"]["logs"])))
    assert sorted(winners.values()) == [200, 429]
    (loser,) = [role for role, status in winners.items() if status == 429]
    assert len(main_calls) + len(research_calls) == 4
    assert main_auth == ["Bearer test@primary"] * len(main_calls)
    assert research_auth == ["Bearer test@research"] * len(research_calls)
    assert [call["temperature"] for call in main_calls] == [1.75] + [0.2] * (len(main_calls) - 1)
    assert all(call["model"] == "local-test" for call in main_calls)
    assert all(
        call["model"] == alternate_model and call["temperature"] == 0.8 and call["max_tokens"] == 32
        for call in research_calls
    )
    audit = decode_audit(result)
    assert audit["task_budget_rejections"] == {loser: 1}
    assert not audit.get("role_budget_rejections") and not audit["violations"]
    usage = aggregate_usage([{"audit": audit}], provider="fixture", model="local-test")
    archive = Archive(tmp_path / "run", "r7")
    recorder = UsageRecorder(archive)
    meter = UsageMeter("r7", recorder)
    meter.record("task-bill", CallContext("r7", "worker_usage", "optimize"), usage.pop("usage"), **usage)
    facts = recorder.facts()
    report = explain(meter.summary(), facts, None)
    rows = {row["role"]: row for row in report["model_roles"]}
    assert rows["default"]["model"] == rows["proposer"]["model"] == "local-test"
    assert rows["researcher"]["model"] == alternate_model
    assert rows["researcher"]["call_count"] == len(research_calls)
    assert rows["proposer"]["call_count"] == len(main_calls) - 1
    assert meter.summary()["known_tokens"] == 24
    assert facts[0]["model"] == ("" if alternate_model != "local-test" else "local-test")
