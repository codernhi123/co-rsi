# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Final request summaries preserve standalone Gateway routing and usage."""

import json

import pytest

from corsi.harness.jiuwenswarm.runtime.prompt_guard import message_audit
from corsi.substrate.sandbox.gateways import chat as model_gateway
from tests.support.replay import Cassette, Interaction, replay_server


@pytest.mark.parametrize(
    "messages",
    [
        [dict(role="system", content="Safety"), dict(role="user", content="Question")],
        [dict(role="system", content="Unicode 中😀\n"), dict(role="user", content="x")],
        [
            dict(role="system", content="one"),
            dict(role="system", content="two"),
            dict(role="assistant", content=None),
        ],
        [
            dict(
                role="user",
                content=[
                    dict(type="text", text="hello"),
                    dict(type="image_url", image_url=dict(url="private://fixture")),
                ],
            )
        ],
        [dict(role="PRIVATE_INVALID_ROLE_FIXTURE", content="private content")],
    ],
)
def test_standalone_gateway_summary_matches_native_guard_without_text(messages):
    expected = message_audit(messages)
    observed = model_gateway.request_message_audit(messages)
    assert observed == expected
    encoded = json.dumps(observed)
    assert "private://fixture" not in encoded and "Unicode" not in encoded and "Question" not in encoded
    assert "PRIVATE_INVALID_ROLE_FIXTURE" not in encoded and "private content" not in encoded


def test_summary_is_of_the_final_forwarded_body_and_does_not_change_it_or_usage(tmp_path):
    answer = dict(
        choices=[dict(message=dict(role="assistant", content="4"), finish_reason="stop")],
        usage=dict(prompt_tokens=7, completion_tokens=2, total_tokens=9),
    )
    cassette = Cassette(
        protocol="chat",
        interactions=[
            Interaction(
                index=0,
                request={"method": "POST", "path": "/v1/chat/completions", "query": {}, "headers": {}, "body": {}},
                response={"status": 200, "headers": {"content-type": "application/json"}, "body_json": answer},
            )
        ],
    )
    cassette_path = tmp_path / "audit_chat.jsonl"
    cassette.save(cassette_path)

    with replay_server(cassette_path, mode="replay") as upstream:
        upstream_url = upstream.base_url
        config = dict(
            max_calls=2,
            timeout=3,
            upstream_stream=False,
            llm=dict(
                api_key="test-secret-not-audit",
                base_url=upstream_url,
                model_name="fixed-model",
                max_tokens=16384,
                reasoning_effort="high",
            ),
        )
        gateway = model_gateway.Gateway(config, tmp_path / "gateway.json")
        messages = [
            dict(role="system", content="PRIVATE_SYSTEM_FIXTURE"),
            dict(role="user", content="PRIVATE_QUESTION_FIXTURE"),
        ]
        request = dict(messages=messages, model="candidate-model", max_tokens=1, reasoning_effort="low")
        before = json.dumps(request)
        status, response = gateway.invoke(request)

    assert status == 200 and json.loads(response) == answer and json.dumps(request) == before
    (req,) = upstream.requests
    body = req["body"]
    assert body == dict(
        messages=messages,
        model="fixed-model",
        max_tokens=16384,
        reasoning_effort="high",
        stream=False,
    )
    (record,) = gateway.audit["records"]
    expected = message_audit(body["messages"])
    assert all(record["request_audit"][key] == value for key, value in expected.items())
    assert record["request_audit"]["max_tokens"] == 16384 and record["request_audit"]["reasoning_effort"] == "high"
    assert record["usage"] == answer["usage"] and record["error"] is None
    audit = (tmp_path / "gateway.json").read_text(encoding="utf-8")
    for private in (
        "PRIVATE_SYSTEM_FIXTURE",
        "PRIVATE_QUESTION_FIXTURE",
        "test-secret-not-audit",
        upstream_url,
    ):
        assert private not in audit
