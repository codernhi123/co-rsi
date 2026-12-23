# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Optional pinned Jiuwen Worker + real loopback SSE; local HTTP only."""

import asyncio
import json
import os
import threading

import pytest

from corsi.adapters.worker.client import AgentClient
from corsi.harness.jiuwenswarm.environment import check_environment
from tests.support.liteagent_http import provider

pytestmark = pytest.mark.live_env


@pytest.fixture(scope="module")
def native_environment():
    directory = os.environ.get("CORSI_JIUWEN_ENVIRONMENT")
    if not directory:
        pytest.skip("Select a managed Linux JiuwenSwarm environment")
    metadata = check_environment(directory)
    return dict(environment=directory, **{key: metadata[key] for key in ("source_dir", "python_executable")})


def client(monkeypatch, llm, native):
    for key, value in dict(
        OPENAI_API_KEY=llm["api_key"],
        OPENAI_BASE_URL=llm["base_url"],
        WORKER_MODEL_NAME=llm["model_name"],
    ).items():
        monkeypatch.setenv(key, value)
    return AgentClient(
        backend="jiuwenswarm",
        worker_execution="process",
        **native,
        upstream_stream=True,
        model_env="WORKER_MODEL_NAME",
        max_turns=1,
        max_calls=10,
        max_tokens=128,
        timeout=90,
        reasoning_effort="high",
    )


def assert_gateway_receipt(result, requests):
    audit = result["upstream_gateway"]
    # The trusted text/no-tools profile skips irrelevant image probes. Every
    # actual request still belongs to the gateway, including any future retry.
    assert len(requests) >= 1
    parts = []
    for request in requests:
        for message in request["messages"]:
            content = message.get("content")
            if isinstance(content, list):
                parts.extend(content)
    assert all(not isinstance(part, dict) or part.get("type") != "image_url" for part in parts)
    assert len(audit["records"]) == result["agent_usage"]["call_count"] == len(requests)
    assert audit["settlement_complete"] and audit["settlement_pending"] == 0
    assert all(
        row["usage"] == dict(prompt_tokens=4, completion_tokens=2, total_tokens=6)
        and row["error"] is None
        and row["response_mode"] == "sse"
        for row in audit["records"]
    )
    assert result["agent_usage"]["usage"] == dict(input_tokens=4 * len(requests), output_tokens=2 * len(requests))
    assert all(
        request["stream"]
        and request["stream_options"] == dict(include_usage=True)
        and request["reasoning_effort"] == "high"
        and request["max_tokens"] == 128
        for request in requests
    )


def test_native_ask_uses_downstream_sse_and_counts_all_actual_calls(native_environment, monkeypatch):
    with provider() as (llm, requests):
        selected = client(monkeypatch, llm, native_environment)
        result = asyncio.run(selected.invoke(instruction="TRAIN_PUBLIC_CLIENT: Return only 42."))
    assert result["error"] is None and result["output"].strip() == "42"
    assert result["agent_usage"]["complete"] is True
    assert_gateway_receipt(result, requests)
    turns = [request for request in requests if "TRAIN_PUBLIC_CLIENT" in json.dumps(request["messages"])]
    assert turns and all(not request.get("tools") for request in turns)
    assert llm["api_key"] not in str(result) and llm["base_url"] not in str(result)


def test_native_cancel_settles_late_gateway_bill_without_accepting_answer(native_environment, monkeypatch):
    started, release = threading.Event(), threading.Event()
    marker = "TRAIN_CANCEL_CLIENT"

    def delay(response):
        if marker in json.dumps(requests[-1]["messages"]):
            started.set()
            assert release.wait(10), "Test did not release late provider billing"
            response["choices"][0]["message"]["content"] = "LATE_PROVIDER_ANSWER"

    with provider(transform=delay) as (llm, requests):
        selected = client(monkeypatch, llm, native_environment)

        async def exercise():
            task = asyncio.create_task(selected.invoke(instruction=marker + ": Return briefly."))
            timer = None
            try:
                assert await asyncio.to_thread(started.wait, 60), "Native Worker did not reach the local provider"
                # The provider runs in a separate thread because bounded
                # gateway exit deliberately settles synchronously after cancel.
                timer = threading.Timer(0.1, release.set)
                timer.start()
                task.cancel()
                with pytest.raises(asyncio.CancelledError) as caught:
                    await task
                return caught.value.agent_result
            finally:
                release.set()
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                if timer is not None:
                    timer.join()

        result = asyncio.run(exercise())
    assert result["error"] and result["agent_usage"]["complete"] is False
    assert "LATE_PROVIDER_ANSWER" not in result["output"] and result["files"] == {}
    assert_gateway_receipt(result, requests)
    assert result["records"] and all(
        record.get("cancelled") and not record["execution_completed"] and not record["committed"]
        for record in result["records"]
    )
    lifecycles = []
    for record in result["records"]:
        for step in record.get("steps", []):
            if step.get("type") == "process_lifecycle":
                lifecycles.append(step["lifecycle"])
    assert lifecycles and all(
        life["scope_closed"] and life["process_exited"] and life["cleanup_error"] is None for life in lifecycles
    )
    assert llm["api_key"] not in str(result) and llm["base_url"] not in str(result)
