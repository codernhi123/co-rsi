# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated LiteAgent baseline seed, gateway receipts, and trace audit contracts."""

import json
import unittest
from io import StringIO

import pytest

from corsi.harness.liteagent import materialize_benchmark
from corsi.harness.liteagent.runner import LiteAgentAdapter
from corsi.harness.liteagent.runtime.audit import TaskAudit
from tests.support.replay import Cassette, Interaction, replay_server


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
