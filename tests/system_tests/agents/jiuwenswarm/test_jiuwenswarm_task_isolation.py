# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real Jiuwen Task/Process CLI through the existing Broker and local HTTP."""

import asyncio
import json
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from corsi.adapters.workers.client import AgentClient
from corsi.agents.jiuwenswarm import materialize_smoke
from corsi.agents.jiuwenswarm.runner import JiuwenSwarmAdapter
from corsi.substrate.sandbox.docker_api import DockerAPI
from corsi.substrate.sandbox.payload import stdout_bytes
from library.algorithms.ahe.operators.optimize.workspace_editor import WorkspaceEditor, run_workspace_turns
from tests.support.liteagent_http import provider
from tests.system_tests.agents.jiuwenswarm.jiuwenswarm_broker import assert_removed, jiuwenswarm_broker

pytestmark = [
    pytest.mark.skipif(
    not os.environ.get("CORSI_JIUWEN_TASK_IMAGE"),
    reason="Requires an explicitly prepared native Jiuwen Task image and Docker socket",
),
    pytest.mark.live_env,
]


@pytest.fixture
def candidate(tmp_path):
    source = tmp_path / "source"
    materialize_smoke(source)
    return source


def adapter(scene, **options):
    return JiuwenSwarmAdapter(
        scene.llm,
        container_image=scene.image,
        model_only_network=True,
        trusted_model_gateway=True,
        upstream_stream=True,
        gateway_reasoning_effort="high",
        max_turns=1,
        max_calls=10,
        timeout=120,
        **options,
    )


def test_real_jiuwen_broker_prompt_answer_usage_and_cleanup(candidate, tmp_path, monkeypatch):
    marker = "JIUWEN_PUBLIC_CONTEXT_45bf"
    (candidate / "prompts/system.md").write_text("Answer with exactly 42. JIUWEN_SYSTEM_f3d1")
    with (
        provider(host="0.0.0.0") as (llm, calls),
        jiuwenswarm_broker(tmp_path, monkeypatch, llm) as scene,
    ):
        output, trace, usage, error = adapter(scene).run_task(candidate, marker, tmp_path / "unused")
        assert error is None and output.strip() == "42", error
        assert any(
            marker in json.dumps(call["messages"]) and "JIUWEN_SYSTEM_f3d1" in json.dumps(call["messages"])
            for call in calls
        )
        assert calls and all(call["stream"] and call["stream_options"]["include_usage"] for call in calls)
        assert usage.llm_calls == len(calls) and usage.total_tokens == 6 * len(calls) and not usage.usage_unknown
        audit = next(row for row in trace if row["type"] == "trusted_model_gateway")
        assert len(audit["records"]) == len(calls) and audit["max_calls"] == 10
        assert all(row["error"] is None and row["response_mode"] == "sse" for row in audit["records"])
        native = [row["record"] for row in trace if row["type"] == "upstream_record"]
        assert any(row.get("type") == "result" and row["status"] == "completed" for row in native)
        task = next(row for row in trace if row["type"] == "task_container")
        assert task["mounts"] == 0 and task["model_only_network"] and task["removed"]
        assert_removed(task["resources"])


def test_real_jiuwen_broker_model_failure_keeps_unknown_usage_and_cleans(candidate, tmp_path, monkeypatch):
    with (
        provider(host="0.0.0.0", failures=1, failure_status=401) as (llm, calls),
        jiuwenswarm_broker(tmp_path, monkeypatch, llm) as scene,
    ):
        output, trace, usage, error = adapter(scene).run_task(candidate, "Reply with 42.", tmp_path / "unused")
        assert error and output == ""
        assert len(calls) == usage.llm_calls == 1 and usage.usage_unknown
        audit = next(row for row in trace if row["type"] == "trusted_model_gateway")
        assert len(audit["records"]) == 1 and audit["records"][0]["status_code"] == 401
        assert audit["records"][0]["usage"] is None
        task = next(row for row in trace if row["type"] == "task_container")
        assert task["removed"]
        assert_removed(task["resources"])


def test_ahe_workspace_turn_retries_with_a_fresh_jiuwen_broker_worker(tmp_path, monkeypatch):
    path = "resource.py"
    parent = {path: b"value = 1\n"}
    workspace = SimpleNamespace(list_paths=lambda: [path], read_bytes=parent.__getitem__, access=lambda _: "editable")
    manifest = dict(changes=[dict(path=path)])
    reply = dict(actions=[dict(op="patch", path=path, old="value = 1", new="value = 2")], manifest=manifest)

    def respond(response):
        response["choices"][0]["message"]["content"] = json.dumps(reply)

    artifacts = {}
    with (
        provider(host="0.0.0.0", failures=1, failure_status=502, transform=respond) as (llm, calls),
        jiuwenswarm_broker(tmp_path, monkeypatch, llm, max_calls=1, timeout=120) as scene,
    ):
        for variable, value in dict(
            OPENAI_API_KEY=scene.llm["api_key"],
            OPENAI_BASE_URL=scene.llm["base_url"],
            WORKER_MODEL_NAME=scene.llm["model_name"],
        ).items():
            monkeypatch.setenv(variable, value)
        client = AgentClient(
            backend="jiuwenswarm",
            worker_execution="broker",
            container_image=scene.image,
            operations=["ask"],
            upstream_stream=True,
            model_env="WORKER_MODEL_NAME",
            reasoning_effort="high",
            max_calls=1,
            max_turns=1,
            max_tokens=16384,
            timeout=120,
        )
        ctx = SimpleNamespace(model=client, record=artifacts.__setitem__)
        result, changes = run_workspace_turns(WorkspaceEditor(workspace), ctx, "Edit the constant.", 1, operation="ask")

    assert json.loads(result) == manifest and changes == {path: b"value = 2\n"}
    assert parent == {path: b"value = 1\n"}
    assert len(calls) == 2 and all(not call.get("tools") for call in calls)
    original, retried = (artifacts[key] for key in ("ahe-workspace-round-0-retry-source", "ahe-workspace-round-0"))
    assert [r["upstream_gateway"]["max_calls"] for r in (original, retried)] == [1, 1]
    assert [r["upstream_gateway"]["records"][0]["status_code"] for r in (original, retried)] == [502, 200]
    assert original["sandbox"]["execution_id"] != retried["sandbox"]["execution_id"]


def test_production_jiuwen_task_has_no_host_secrets_or_direct_model_route(candidate, tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def pause(response):
        entered.set()
        if not release.wait(90):
            raise AssertionError("Isolation probe did not release its local provider")

    canary = tmp_path / ("controller-only-" + uuid.uuid4().hex)
    canary.write_text("CONTROLLER_PRIVATE_CANARY")
    scope = dict(run_id="jiuwen-isolation-" + uuid.uuid4().hex, execution_id=uuid.uuid4().hex, task_id="one")
    with (
        provider(host="0.0.0.0", transform=pause) as (llm, calls),
        jiuwenswarm_broker(tmp_path, monkeypatch, llm) as scene,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        future = pool.submit(adapter(scene).run_task, candidate, "Reply with 42.", tmp_path / "unused", scope)
        try:
            until = time.monotonic() + 100
            while not entered.wait(0.1):
                if future.done():
                    pytest.fail("Task failed before the isolation probe: " + str(future.result()[-1]))
                assert time.monotonic() < until, "Jiuwen Task did not reach the local provider"
            _, record = scene.broker._load(scope["run_id"], scope["execution_id"])
            info = scene.broker._owned(record, "task")
            assert info["State"]["Running"]
            if info.get("Mounts") or info.get("Config", {}).get("Volumes"):
                raise AssertionError("Jiuwen Task has an unexpected filesystem mount")
            environment = info["Config"].get("Env", [])
            env_text = json.dumps(environment)
            contains_private_config = any(
                marker in env_text
                for marker in (
                    llm["api_key"],
                    "CORSI_GATEWAY_CONFIG=",
                    "CORSI_BROKER_SECRET_FILE=",
                )
            )
            if contains_private_config or ("OPENAI_API_KEY=task-local-placeholder") not in environment:
                raise AssertionError("Jiuwen Task environment boundary failed")
            networks = info["NetworkSettings"]["Networks"]
            assert list(networks) == [record["resources"]["network"]]
            network = scene.broker._owned(record, "network")
            assert network["Internal"] is True
            endpoint = urlsplit(scene.llm["base_url"])
            broker_url = urlsplit(os.environ["CORSI_BROKER_URL"])
            spec = dict(
                paths=[str(canary), "/var/run/docker.sock", "/run/secrets/model.env"],
                host=endpoint.hostname,
                ports=[endpoint.port, broker_url.port],
            )
            code = "import json,os,socket\nspec=json.loads(" + repr(json.dumps(spec)) + ")\n"
            code += "results={'paths_absent':all(not os.path.exists(p) for p in spec['paths'])}\n"
            code += "for index,port in enumerate(spec['ports']):\n"
            code += (
                " try:\n  connection=socket.create_connection((spec['host'],port),timeout=1)\n"
                "  connection.close()\n  blocked=False\n"
            )
            code += " except OSError:\n  blocked=True\n"
            code += " results['route_'+str(index)+'_blocked']=blocked\nprint(json.dumps(results))\n"
            engine = DockerAPI()
            execution = engine.json(
                "POST",
                f"/containers/{info['Id']}/exec",
                dict(
                    AttachStdout=True,
                    AttachStderr=True,
                    Tty=False,
                    Cmd=["/opt/corsi-env/bin/python", "-B", "-c", code],
                ),
            )
            raw = engine.request("POST", f"/exec/{execution['Id']}/start", dict(Detach=False, Tty=False))
            ended = engine.json("GET", f"/exec/{execution['Id']}/json")
            assert ended["Running"] is False and ended["ExitCode"] == 0
            assert json.loads(stdout_bytes(raw)) == dict(paths_absent=True, route_0_blocked=True, route_1_blocked=True)
        finally:
            release.set()
        output, trace, usage, error = future.result(timeout=120)
        assert error is None and output.strip() == "42", error
        assert usage.llm_calls == len(calls) and not usage.usage_unknown
        assert_removed(next(row for row in trace if row["type"] == "task_container")["resources"])


def test_cancelled_jiuwenswarm_task_preserves_pending_gateway_fact_and_cleans(candidate, tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def pause(response):
        entered.set()
        release.wait(60)

    scopes = tmp_path / "sandbox-scopes"
    monkeypatch.setenv("CORSI_SANDBOX_SCOPES", str(scopes))
    identity = dict(run_id="jiuwen-cancel-" + uuid.uuid4().hex, execution_id=uuid.uuid4().hex, task_id="one")
    with (
        provider(host="0.0.0.0", transform=pause) as (llm, calls),
        jiuwenswarm_broker(tmp_path, monkeypatch, llm) as scene,
    ):

        async def exercise():
            task = asyncio.create_task(
                adapter(scene).arun_task(candidate, "Never accept a late answer.", tmp_path / "unused", identity)
            )
            try:
                assert await asyncio.to_thread(entered.wait, 100), "No local model request started"
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 30)
            finally:
                release.set()
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

        asyncio.run(exercise())
        receipts = [json.loads(path.read_text()) for path in scopes.glob("*.json")]
        assert len(receipts) == 1
        receipt = receipts[0]
        assert receipt["cleanup_confirmed"] and receipt["audit_saved"]
        records = receipt["audit"]["records"]
        assert len(records) == len(calls) == 1
        assert records[0]["usage"] is None and records[0]["error"]
        _, record = scene.broker._load(identity["run_id"], identity["execution_id"])
        assert record["cleanup_confirmed"]
        assert_removed(record["resources"])
