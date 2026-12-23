# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Stream collection preserves tools, terminal usage, authority and failure visibility."""

import asyncio
import json
import os
import sys
from io import BytesIO

import pytest

from corsi.adapters.worker.client import AgentClient
from corsi.adapters.worker.streaming import worker_gateway
from corsi.substrate.process.supervision import ProcessRun
from corsi.substrate.sandbox.gateways.chat import read_chat_stream
from tests.support.gateway_provider import body, call, server
from tests.support.liteagent_http import provider


def test_collects_incremental_text_tools_and_terminal_usage():
    events = [
        dict(
            id="test",
            model="model",
            choices=[
                dict(
                    index=0,
                    delta=dict(
                        content="中",
                        reasoning_content="think",
                        tool_calls=[dict(index=1, id="b", function=dict(name="read_file", arguments="{"))],
                    ),
                    finish_reason=None,
                )
            ],
        ),
        dict(
            choices=[
                dict(
                    index=0,
                    delta=dict(
                        content="文",
                        tool_calls=[
                            dict(index=0, id="a", function=dict(name="list_files", arguments="{}")),
                            dict(index=1, function=dict(arguments="}")),
                        ],
                    ),
                    finish_reason="tool_calls",
                )
            ]
        ),
        dict(choices=[], usage=dict(prompt_tokens=4, completion_tokens=2, total_tokens=6)),
    ]
    result = read_chat_stream(stream(events), 10)
    message = result["choices"][0]["message"]
    assert message["content"] == "中文" and message["reasoning_content"] == "think"
    assert [t["id"] for t in message["tool_calls"]] == ["a", "b"]
    assert message["tool_calls"][1]["function"]["arguments"] == "{}"
    assert result["usage"]["total_tokens"] == 6
    partial = [
        dict(
            choices=[dict(index=0, delta=dict(content="partial"), finish_reason=None)],
            usage=dict(prompt_tokens=4, completion_tokens=1, total_tokens=5),
        ),
        dict(choices=[dict(index=0, delta={}, finish_reason="stop")]),
    ]
    receipts = []
    assert read_chat_stream(stream(partial), 1, receipts.append)["usage"] is None and not receipts


@pytest.mark.parametrize(
    "events,done",
    [
        ([dict(error=dict(message="private provider body"))], True),
    ],
)
def test_incomplete_or_failed_stream_is_never_success(events, done):
    with pytest.raises(ValueError):
        read_chat_stream(stream(events, done), 10)


def test_http_failure_is_not_retried_or_parsed_as_success(tmp_path):
    import urllib.error

    with (
        provider(failures=1, failure_status=502) as (llm, requests),
        server(tmp_path, llm) as (gateway, url),
    ):
        gateway.config["upstream_stream"] = True
        with pytest.raises(urllib.error.HTTPError) as error:
            call(url, body())
        assert error.value.code == 502 and len(requests) == 1
        assert gateway.audit["records"][0]["error"] == "Model HTTP 502"
        assert gateway.audit["records"][0]["usage"] is None and gateway.audit["stopped"]


@pytest.mark.parametrize("known_usage", [True])
def test_truncated_stream_keeps_only_observed_usage_and_never_success(tmp_path, monkeypatch, known_usage):
    import http.client

    from corsi.substrate.sandbox.gateways.chat import Gateway

    usage = dict(prompt_tokens=4, completion_tokens=2, total_tokens=6)

    class Response(BytesIO):
        status = 200

        def getheader(self, name, default=""):
            return "text/event-stream"

    events = [dict(choices=[dict(index=0, delta=dict(content="partial"), finish_reason="stop")])]
    if known_usage:
        events.append(dict(choices=[], usage=usage))
    response = Response(stream(events, done=False).read())

    class Connection:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, *args):
            pass

        @staticmethod
        def getresponse():
            return response

        def close(self):
            pass

    monkeypatch.setattr(http.client, "HTTPConnection", Connection)
    gateway = Gateway(
        dict(
            llm=dict(
                model_name="fixed",
                max_tokens=512,
                api_key="private-key",
                base_url="http://unused.invalid/v1",
            ),
            max_calls=1,
            timeout=1,
            upstream_stream=True,
        ),
        tmp_path / "audit.json",
    )
    status, raw = gateway.invoke(body())
    record = gateway.audit["records"][0]
    assert status == 502 and gateway.audit["stopped"]
    assert record["usage"] == (usage if known_usage else None)
    assert record["response_mode"] == "sse" and record["error_stage"] == "response_stream"
    assert b"partial" not in raw and "private-key" not in json.dumps(gateway.audit)


@pytest.mark.parametrize("missing_usage", [True])
def test_worker_stream_uses_gateway_and_terminal_usage(monkeypatch, missing_usage):
    def transform(response):
        if missing_usage:
            response.pop("usage")

    with provider(transform=transform) as (llm, requests):
        for key, value in dict(
            OPENAI_API_KEY=llm["api_key"],
            OPENAI_BASE_URL=llm["base_url"],
            MODEL_NAME=llm["model_name"],
        ).items():
            monkeypatch.setenv(key, value)
        client = AgentClient(model_api="chat_completions", upstream_stream=True)
        result = asyncio.run(client.invoke(messages=[dict(role="user", content="Return 42")]))
        assert len(requests) == 1 and requests[0]["stream"]
        assert result["agent_usage"]["complete"] == (not missing_usage)
        assert result["agent_usage"]["call_count"] == 1
        assert result["upstream_gateway"]["records"][0]["response_mode"] == "sse"
        assert llm["api_key"] not in str(result)


def test_worker_child_bypasses_proxy_only_for_loopback(tmp_path):
    program = """
import json
import os
import sys
import urllib.request

request = urllib.request.Request(
    sys.argv[1] + "/chat/completions",
    data=json.dumps({"messages": [{"role": "user", "content": "Return 42"}]}).encode(),
    headers={"Content-Type": "application/json"},
)
with urllib.request.urlopen(request, timeout=5) as response:
    assert response.status == 200
print(json.dumps([os.environ["http_proxy"], os.environ["no_proxy"]]))
"""
    env = dict(os.environ, http_proxy="http://127.0.0.1:1", no_proxy="other.internal")
    env.pop("REQUEST_METHOD", None)

    with provider() as (llm, requests):
        with worker_gateway(llm, max_calls=1, timeout=10) as (routed, audit):
            process = ProcessRun()
            output, errors = asyncio.run(
                process.execute(
                    [sys.executable, "-c", program, routed["base_url"]],
                    b"",
                    cwd=tmp_path,
                    env=env,
                    timeout=10,
                )
            )
        assert process.process.returncode == 0, errors.decode()
        assert len(requests) == 1 and len(audit["records"]) == 1
        proxy, bypass = json.loads(output)
        assert proxy == env["http_proxy"]
        assert set(bypass.split(",")) == {"other.internal", "127.0.0.1", "localhost", "::1"}
        assert env["no_proxy"] == "other.internal"


def stream(events, done=True):
    raw = b": heartbeat\n\n" + b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events)
    return BytesIO(raw + (b"data: [DONE]\n\n" if done else b""))
