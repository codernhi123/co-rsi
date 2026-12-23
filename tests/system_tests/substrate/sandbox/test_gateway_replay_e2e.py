# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Deterministic replay E2E verification across Chat, Responses, and Messages gateways."""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from http.server import ThreadingHTTPServer

import httpx
import pytest

from corsi.adapters.shared.backends import create_target
from corsi.harness.liteagent import materialize_benchmark
from corsi.substrate.sandbox.gateways.chat import Gateway, handler
from corsi.substrate.sandbox.gateways.messages import MessagesGateway
from corsi.substrate.sandbox.gateways.messages import handler as messages_handler
from corsi.substrate.sandbox.gateways.responses import ResponsesGateway
from tests.support.paths import PROJECT
from tests.support.replay import replay_server

pytestmark = pytest.mark.replay_e2e
CASSETTES = PROJECT / "tests/cassettes/gateways"


@contextmanager
def _serve_gateway(gateway_handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), gateway_handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1"
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


def test_chat_gateway_and_liteagent_replay_roundtrip(tmp_path):
    candidate = materialize_benchmark(tmp_path / "candidate")
    work = tmp_path / "workspace"
    work.mkdir()
    with replay_server(CASSETTES / "chat_tool_roundtrip.jsonl", mode="replay") as upstream:
        gateway = Gateway(
            {
                "llm": upstream.llm_config(
                    model_name="fixed-chat-model",
                    max_tokens=512,
                    reasoning_effort="high",
                ),
                "max_calls": 3,
                "timeout": 10,
                "upstream_stream": True,
            },
            tmp_path / "chat-audit.json",
        )
        with _serve_gateway(handler(gateway)) as gw_url:
            client_llm = {
                "api_key": "candidate-placeholder",
                "base_url": gw_url,
                "model_name": "fixed-chat-model",
                "max_tokens": 32,
            }
            answer, steps, usage, error = create_target(
                client_llm,
                max_turns=4,
                enable_file_tools=True,
            ).run_task(candidate, "Edit editable.txt and return 42", work)

    assert error is None, (error, steps)
    assert answer == "42"
    assert (work / "editable.txt").read_text(encoding="utf-8") == "updated"
    assert len(upstream.requests) == 2
    assert all(req["path"] == "/v1/chat/completions" for req in upstream.requests)
    assert all(req["body"]["model"] == "fixed-chat-model" for req in upstream.requests)
    assert all(req["body"]["max_tokens"] == 512 for req in upstream.requests)
    assert len(gateway.audit["records"]) == 2
    assert gateway.audit["violations"] == []
    assert [r["usage"]["total_tokens"] for r in gateway.audit["records"]] == [30, 36]
    assert usage.total_tokens == 66


def test_responses_gateway_replay_sse_streaming_and_usage(tmp_path):
    with replay_server(CASSETTES / "responses_tool_roundtrip.jsonl", mode="replay") as upstream:
        gateway = ResponsesGateway(
            {
                "llm": upstream.llm_config(
                    model_name="fixed-responses-model",
                    max_tokens=2048,
                    reasoning_effort="high",
                ),
                "max_calls": 3,
                "timeout": 10,
                "downstream_sse": True,
            },
            tmp_path / "responses-audit.json",
        )
        with _serve_gateway(handler(gateway)) as gw_url:
            resp1 = httpx.post(
                f"{gw_url}/responses",
                json={
                    "model": "candidate-override",
                    "stream": True,
                    "max_output_tokens": 1,
                    "input": [{"role": "user", "content": "Run exec_command and report evidence."}],
                },
                timeout=10,
            )
            resp2 = httpx.post(
                f"{gw_url}/responses",
                json={
                    "model": "candidate-override",
                    "stream": True,
                    "max_output_tokens": 1,
                    "input": [
                        {"role": "user", "content": "Run exec_command and report evidence."},
                        {"type": "function_call_output", "call_id": "call_exec_1", "output": "LOCAL_TOOL_EVIDENCE_731"},
                    ],
                },
                timeout=10,
            )

    assert resp1.status_code == 200 and resp2.status_code == 200
    events1 = [json.loads(line[6:]) for line in resp1.text.splitlines() if line.startswith("data: ")]
    events2 = [json.loads(line[6:]) for line in resp2.text.splitlines() if line.startswith("data: ")]
    assert [ev["type"] for ev in events1] == [
        "response.created",
        "response.function_call_arguments.delta",
        "response.output_item.done",
        "response.completed",
    ]
    assert events2[-1]["type"] == "response.completed"
    assert len(gateway.audit["records"]) == 2
    assert gateway.audit["violations"] == []
    first_usage, second_usage = (r["usage"] for r in gateway.audit["records"])
    assert first_usage["total_tokens"] == 25
    assert first_usage["prompt_tokens_details"]["cached_tokens"] == 4
    assert first_usage["completion_tokens_details"]["reasoning_tokens"] == 2
    assert second_usage["total_tokens"] == 36
    assert all(req["body"]["model"] == "fixed-responses-model" for req in upstream.requests)
    assert all(req["body"]["max_output_tokens"] == 2048 for req in upstream.requests)


def test_messages_gateway_replay_sse_streaming_and_usage(tmp_path):
    with replay_server(CASSETTES / "messages_tool_roundtrip.jsonl", mode="replay") as upstream:
        gateway = MessagesGateway(
            {
                "llm": upstream.llm_config(
                    model_name="fixed-messages-model",
                    max_tokens=256,
                    reasoning_effort="high",
                ),
                "claude_messages": True,
                "max_calls": 3,
                "timeout": 10,
            },
            tmp_path / "messages-audit.json",
        )
        with _serve_gateway(messages_handler(gateway)) as gw_url:
            resp1 = httpx.post(
                f"{gw_url}/messages",
                json={
                    "model": "fixed-messages-model",
                    "stream": True,
                    "max_tokens": 1024,
                    "messages": [{"role": "user", "content": "Inspect probe.txt with Bash"}],
                },
                timeout=10,
            )
            resp2 = httpx.post(
                f"{gw_url}/messages",
                json={
                    "model": "fixed-messages-model",
                    "stream": True,
                    "max_tokens": 1024,
                    "messages": [
                        {"role": "user", "content": "Inspect probe.txt with Bash"},
                        {
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "tool_use",
                                    "id": "toolu_replay_1",
                                    "name": "Bash",
                                    "input": {"command": "cat probe.txt"},
                                }
                            ],
                        },
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": "toolu_replay_1",
                                    "content": "CLAUDE_REPLAY_OK",
                                }
                            ],
                        },
                    ],
                },
                timeout=10,
            )

    assert resp1.status_code == 200 and resp2.status_code == 200
    assert "event: message_start" in resp1.text and '"stop_reason": "tool_use"' in resp1.text
    assert '"text": "CLAUDE_REPLAY_OK"' in resp2.text and '"stop_reason": "end_turn"' in resp2.text
    assert len(gateway.audit["records"]) == 2
    assert gateway.audit["violations"] == []
    r1, r2 = gateway.audit["records"]
    assert r1["finish_reason"] == "tool_use"
    assert r1["usage"] == {
        "prompt_tokens": 20,
        "completion_tokens": 6,
        "total_tokens": 26,
        "prompt_tokens_details": {"cached_tokens": 3},
    }
    assert r2["finish_reason"] == "end_turn"
    assert r2["usage"] == {
        "prompt_tokens": 34,
        "completion_tokens": 4,
        "total_tokens": 38,
        "prompt_tokens_details": {"cached_tokens": 5},
    }
    assert all(req["body"]["model"] == "fixed-messages-model" for req in upstream.requests)
    assert all(req["body"]["max_tokens"] == 256 for req in upstream.requests)


def test_gateway_replay_fault_injection_stops_after_upstream_502(tmp_path):
    fault = {0: {"status": 502, "body": {"error": {"message": "injected upstream 502", "type": "server_error"}}}}
    with replay_server(CASSETTES / "chat_tool_roundtrip.jsonl", mode="replay", faults=fault) as upstream:
        gateway = Gateway(
            {
                "llm": upstream.llm_config(model_name="fixed-chat-model", max_tokens=256),
                "max_calls": 3,
                "timeout": 10,
                "upstream_stream": True,
            },
            tmp_path / "fault-audit.json",
        )
        status, _ = gateway.invoke({"messages": [{"role": "user", "content": "Trigger fault"}]})
        assert status == 502
        assert gateway.audit["stopped"] is True
        assert gateway.audit["records"][0]["usage"] is None
        with pytest.raises(ValueError, match="exhausted or gateway stopped"):
            gateway.invoke({"messages": [{"role": "user", "content": "Should fail locally"}]})
    assert len(upstream.requests) == 1
