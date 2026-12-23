# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Trusted usage evidence from a Messages provider response."""

import http.client
import json
import time
from io import BytesIO

import pytest

from corsi.substrate.sandbox.gateways.messages import MessagesGateway, handler
from tests.support.codex_provider import provider, wire_events
from tests.support.replay import Cassette, Interaction, replay_server


def test_messages_followup_after_transport_failure_keeps_retryable_audit(tmp_path, monkeypatch):
    from corsi.adapters.target.harness.agent import classify_failure

    gateway = MessagesGateway(
        dict(
            llm=dict(model_name="fixture", api_key="fixture", base_url="http://fixture", max_tokens=16),
            timeout=5,
            max_calls=3,
        ),
        tmp_path / "audit.json",
    )

    def disconnect(*args, **kwargs):
        raise http.client.RemoteDisconnected("connection closed")

    monkeypatch.setattr(http.client, "HTTPConnection", disconnect)
    request = dict(model="fixture", stream=True, messages=[])
    assert gateway.invoke(request)[0] == 502
    request_handler = handler(gateway)
    response = request_handler.__new__(request_handler)
    raw = json.dumps(request).encode()
    response.path = "/v1/messages"
    response.headers = {"Content-Length": str(len(raw))}
    response.rfile = BytesIO(raw)
    response.wfile = BytesIO()
    statuses = []
    response.send_response = statuses.append
    response.send_header = lambda *_: None
    response.end_headers = lambda: None
    response.do_POST()

    assert statuses == [502] and not gateway.audit["violations"]
    (record,) = gateway.audit["records"]
    assert (record["error_stage"], record["error_kind"], record["network_error_type"]) == (
        "request",
        "http_protocol",
        "remote_disconnect",
    )
    trace = [dict(record, type="model_usage")]
    assert classify_failure(record["error"], trace, scoreable_workspace=True) == "transient"
    trace.append(dict(type="trusted_model_gateway", violations=["Messages request violated gateway policy"]))
    assert classify_failure(record["error"], trace, scoreable_workspace=True) == "execution"


def test_messages_requires_final_output_usage(tmp_path):
    events = [
        {"type": "message_start", "message": {"usage": {"input_tokens": 12, "output_tokens": 0}}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {}},
        {"type": "message_stop"},
    ]
    cassette = Cassette(
        protocol="messages",
        interactions=[
            Interaction(
                index=0,
                request={"method": "POST", "path": "/v1/messages", "query": {}, "headers": {}, "body": {}},
                response={
                    "status": 200,
                    "headers": {"content-type": "text/event-stream"},
                    "sse_chunks": [f"event: {ev['type']}\ndata: {json.dumps(ev)}\n\n" for ev in events],
                },
            )
        ],
    )
    cassette_path = tmp_path / "messages_usage.jsonl"
    cassette.save(cassette_path)

    with replay_server(cassette_path, mode="replay") as upstream:
        base_url = f"{upstream.root_url}/tenant/claude/"
        gateway = MessagesGateway(
            dict(
                llm=dict(model_name="fixture", api_key="fixture", base_url=base_url, max_tokens=16),
                timeout=5,
                max_calls=1,
            ),
            tmp_path / "audit.json",
        )
        status, _ = gateway.invoke(dict(model="fixture", stream=True, messages=[]))

    assert status == 200 and [req["path"] for req in upstream.requests] == ["/tenant/claude/v1/messages"]
    (record,) = gateway.audit["records"]
    assert record["finish_reason"] == "end_turn"
    assert record["usage"] is None


def test_claude_wire_uses_broker_model_policy_and_drops_cli_metadata():
    from corsi.substrate.sandbox.gateways.messages import _request_body

    llm = dict(model_name="fixture", max_tokens=64, reasoning_effort="high")
    request = dict(
        model="fixture",
        stream=True,
        messages=[],
        max_tokens=1024,
        thinking={"type": "disabled"},
        output_config={"effort": "low"},
        metadata={"user_id": "local-cli-session"},
        context_management={"edits": []},
    )
    assert _request_body(request, llm, claude=True) == dict(
        model="fixture",
        stream=True,
        messages=[],
        max_tokens=64,
        thinking={"type": "adaptive"},
        output_config={"effort": "high"},
    )
    with pytest.raises(ValueError, match="Invalid Messages request"):
        _request_body(request, llm)
    request["tools"] = [{"name": "search", "type": "web_search_20250305", "input_schema": {}}]
    with pytest.raises(ValueError, match="candidate-defined tool schemas"):
        _request_body(request, llm, claude=True)


def test_messages_headers_and_body_share_the_request_deadline(tmp_path):
    def answer(http):
        raw = wire_events(
            dict(type="message_start", message=dict(usage=dict(input_tokens=12))),
            dict(type="message_delta", delta=dict(stop_reason="end_turn"), usage=dict(output_tokens=7)),
            dict(type="message_stop"),
        )
        time.sleep(0.35)
        http.send_response(200)
        http.send_header("Content-Type", "text/event-stream")
        http.send_header("Content-Length", str(len(raw)))
        http.end_headers()
        time.sleep(0.35)
        http.wfile.write(raw)

    with provider([answer]) as (url, requests):
        gateway = MessagesGateway(
            dict(
                llm=dict(model_name="fixture", api_key="fixture", base_url=url, max_tokens=16),
                timeout=0.5,
                max_calls=1,
            ),
            tmp_path / "audit.json",
        )
        status, _ = gateway.invoke(dict(model="fixture", stream=True, messages=[]))
    assert status == 502 and len(requests) == 1
    (record,) = gateway.audit["records"]
    assert record["error_kind"] == "timeout" and record["usage"] is None
