# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated LiteAgent baseline seed, transport boundary, gateway receipts, and trace audit contracts."""

import asyncio
import base64
import json
import unittest
from io import StringIO

import pytest
import yaml

from corsi.adapters.shared import broker_task as broker_target
from corsi.harness.liteagent import materialize_benchmark
from corsi.harness.liteagent.runner import LiteAgentAdapter
from corsi.harness.liteagent.runtime.audit import TaskAudit
from tests.support.replay import Cassette, Interaction, replay_server


def test_transport_contains_only_resources_and_public_question(tmp_path, monkeypatch):
    default_seed = materialize_benchmark(tmp_path / "default")
    assert not yaml.safe_load((default_seed / "agent.yaml").read_text())["tools"]
    source = materialize_benchmark(tmp_path / "source", profile="benchmark-initial")
    (tmp_path / "private-answer.txt").write_text("PRIVATE_CANARY")
    captured = []

    class Client:
        @staticmethod
        def execute(request, **kwargs):
            captured.append(request)
            raise RuntimeError("payload captured before dispatch")

    monkeypatch.setattr(broker_target, "client_from_environment", Client)
    adapter = LiteAgentAdapter(
        dict(
            api_key="real-key-canary",
            base_url="http://private-provider",
            model_name="fixture",
            max_tokens=128,
        ),
        max_turns=10,
        timeout=300,
        container_image="local:test",
    )
    with pytest.raises(RuntimeError, match="payload captured"):
        asyncio.run(broker_target.run_task(adapter, source, "PUBLIC_QUESTION"))
    data = json.loads(base64.b64decode(captured[0]["files"]["corsi-task-request.json"]))
    assert data["question"] == "PUBLIC_QUESTION"
    assert "PRIVATE_CANARY" not in json.dumps(data) and "private-answer.txt" not in data["files"]
    assert "real-key-canary" not in json.dumps(captured) and "private-provider" not in json.dumps(captured)
    assert data["config"]["api_key"] == "task-local-placeholder"
    assert captured[0]["profile"] == "container"
    (source / "outside").symlink_to(tmp_path / "private-answer.txt")
    with pytest.raises(ValueError, match="links"):
        asyncio.run(broker_target.run_task(adapter, source, "PUBLIC_QUESTION"))
    assert len(captured) == 1


@pytest.mark.parametrize(
    "upstream_stream,fail_first",
    [
        pytest.param(False, False, id="json-success"),
        pytest.param(True, True, id="sse-request-http-502"),
    ],
)
def test_liteagent_gateway_receipt(tmp_path, upstream_stream, fail_first):
    source = materialize_benchmark(tmp_path / "source")
    working = tmp_path / "task"
    working.mkdir()
    response_body = {
        "id": "local-test",
        "object": "chat.completion",
        "created": 1,
        "model": "local-test",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "42"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
    }
    if upstream_stream:
        chunk = {
            **response_body,
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": "42"}, "finish_reason": "stop"}],
        }
        recorded_resp = {
            "status": 200,
            "headers": {"content-type": "text/event-stream"},
            "sse_chunks": [f"data: {json.dumps(chunk)}\n\n", "data: [DONE]\n\n"],
        }
    else:
        recorded_resp = {"status": 200, "headers": {"content-type": "application/json"}, "body_json": response_body}

    cassette_path = tmp_path / "liteagent_receipt.jsonl"
    Cassette(
        protocol="chat",
        interactions=[
            Interaction(
                index=0,
                request={"method": "POST", "path": "/v1/chat/completions", "query": {}, "headers": {}, "body": {}},
                response=recorded_resp,
            )
        ],
    ).save(cassette_path)
    faults = (
        {0: {"status": 502, "body": {"error": {"message": "injected transport uncertainty", "type": "server_error"}}}}
        if fail_first
        else None
    )

    with replay_server(cassette_path, mode="replay", faults=faults) as upstream:
        adapter = LiteAgentAdapter(
            dict(upstream.llm_config(), model_api="chat_completions", llm_max_retries=2),
            max_turns=2,
            max_calls=3,
            timeout=20,
            trusted_model_gateway=upstream_stream,
            upstream_stream=upstream_stream,
        )
        answer, steps, usage, error = adapter.run_task(source, "Return only 42.", working)
    audit = next(step for step in steps if step["type"] == "trusted_model_gateway")
    (request,) = upstream.requests
    req_body = request["body"]
    (record,) = audit["records"]
    assert request["path"].endswith("/chat/completions")
    assert req_body.get("stream", False) is upstream_stream
    if upstream_stream:
        assert req_body["stream_options"] == {"include_usage": True}
    else:
        assert "stream_options" not in req_body
    assert usage.llm_calls == 1
    if fail_first:
        assert not answer and "Model HTTP 502" in error
        assert record["status_code"] == 502 and record["response_mode"] == "json"
        assert record["usage"] is None
        assert audit["violations"]
        assert usage.usage_unknown and usage.missing_usage_calls == 1
        assert usage.total_tokens == 0
    else:
        assert (answer, error) == ("42", None)
        assert record["status_code"] == 200
        assert record["response_mode"] == ("sse" if upstream_stream else "json")
        assert not audit["violations"]
        assert usage.total_tokens == 6 and not usage.usage_unknown


class ReportTests(unittest.TestCase):
    def test_persisted_trace_preserves_nested_redacted_key_collisions(self):
        stream = StringIO()
        audit = TaskAudit(stream, ["fake-one", "fake-two"])
        frame = (
            json.dumps(
                {
                    "event": {
                        "kind": "fixture",
                        "data": {
                            "fake-one": {"fake-one": "first", "fake-two": "second"},
                            "fake-two": "third",
                            "[REDACTED]": "fourth",
                        },
                    }
                }
            ).encode()
            + b"\n"
        )
        audit.receive(frame[:20])
        self.assertEqual(stream.getvalue(), "")
        audit.receive(frame[20:])
        text = stream.getvalue()
        self.assertNotIn("fake-one", text)
        self.assertNotIn("fake-two", text)
        data = json.loads(text)["data"]
        self.assertEqual(len(data), 3)
        self.assertEqual(set(data["[REDACTED]"].values()), {"first", "second"})
        self.assertIn("third", data.values())
        self.assertIn("fourth", data.values())
