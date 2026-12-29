# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests and cassette hygiene invariants for tests.support.replay."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from tests.support.paths import PROJECT
from tests.support.replay import (
    Cassette,
    CassetteMissError,
    ProtocolError,
    replay_server,
    scan_cassette_secrets,
)

pytestmark = pytest.mark.unit


def _post_json(url: str, body: dict, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    req_headers = {"Content-Type": "application/json", **(headers or {})}
    request = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=req_headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, {k.lower(): v for k, v in response.headers.items()}, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read()


def test_record_then_strict_offline_replay_sse_and_scrubs_secrets(tmp_path):
    sse_payload = (
        b'data: {"id":"chunk-1","choices":[{"delta":{"content":"hel"}}]}\n\n'
        b'data: {"id":"chunk-2","choices":[{"delta":{"content":"lo"},"finish_reason":"stop"}]}\n\n'
        b"data: [DONE]\n\n"
    )
    upstream_hits = []

    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, *_: object) -> None:
            pass

        def do_POST(self) -> None:  # noqa: N802
            size = int(self.headers.get("Content-Length") or "0")
            upstream_hits.append((self.path, json.loads(self.rfile.read(size))))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("X-Upstream-Trace", "ok")
            self.send_header("Content-Length", str(len(sse_payload)))
            self.end_headers()
            self.wfile.write(sse_payload)

    cassette_path = tmp_path / "chat.jsonl"
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    thread = threading.Thread(target=upstream.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        upstream_url = f"http://127.0.0.1:{upstream.server_port}/v1"
        with replay_server(
            cassette_path,
            mode="record",
            upstream_url=upstream_url,
            protocol="chat",
            model="test-chat",
        ) as srv:
            status, headers, raw = _post_json(
                f"{srv.base_url}/chat/completions",
                {"messages": [{"role": "user", "content": "hi"}], "stream": True},
                headers={"Authorization": "Bearer sk-live-secret-token-1234567890", "X-Api-Key": "secret-key"},
            )
            assert status == 200
            assert "text/event-stream" in headers.get("content-type", "")
            assert raw == sse_payload
    finally:
        upstream.shutdown()
        upstream.server_close()
        thread.join(timeout=5)

    assert len(upstream_hits) == 1
    assert scan_cassette_secrets(cassette_path) == []
    disk_text = cassette_path.read_text(encoding="utf-8")
    assert "sk-live-secret-token-1234567890" not in disk_text
    assert '"<REDACTED>"' in disk_text

    loaded = Cassette.load(cassette_path)
    assert loaded.protocol == "chat"
    assert len(loaded.interactions) == 1
    assert len(loaded.interactions[0].response["sse_chunks"]) == 3

    with replay_server(cassette_path, mode="replay") as srv:
        status, headers, raw = _post_json(
            f"{srv.base_url}/chat/completions",
            {"messages": [{"role": "user", "content": "hi"}], "stream": True},
        )
        assert status == 200
        assert headers.get("x-upstream-trace") == "ok"
        assert raw == sse_payload


def test_ci_env_blocks_record_mode(tmp_path, monkeypatch):
    monkeypatch.setenv("CI", "true")
    with pytest.raises(RuntimeError, match="CORSI_REPLAY_MODE must be 'replay' in CI"):
        with replay_server(tmp_path / "blocked.jsonl", mode="record", upstream_url="http://127.0.0.1:1"):
            pass


def test_sequence_miss_and_exhaustion_fail_loudly(tmp_path):
    cassette = Cassette(protocol="http")
    cassette_path = tmp_path / "single.jsonl"
    from tests.support.replay import Interaction

    cassette.interactions.append(
        Interaction(
            index=0,
            request={"method": "POST", "path": "/v1/chat/completions", "query": {}, "headers": {}, "body": {"a": 1}},
            response={"status": 200, "headers": {"content-type": "application/json"}, "body_json": {"ok": True}},
        )
    )
    cassette.save(cassette_path)

    def _trigger_sequence_mismatch():
        with replay_server(cassette_path, mode="replay") as srv:
            status, _, _ = _post_json(f"{srv.base_url}/responses", {"a": 1})
            assert status == 500

    with pytest.raises(CassetteMissError, match="Sequence mismatch"):
        _trigger_sequence_mismatch()

    with replay_server(cassette_path, mode="replay", allow_errors=True) as srv:
        s1, _, body1 = _post_json(f"{srv.base_url}/chat/completions", {"a": 1})
        s2, _, _ = _post_json(f"{srv.base_url}/chat/completions", {"a": 2})
        assert s1 == 200 and json.loads(body1) == {"ok": True}
        assert s2 == 500
    assert any("exhausted" in str(err).lower() for err in srv.errors)


def test_key_match_ignores_volatile_fields_and_supports_fault_injection(tmp_path):
    from tests.support.replay import Interaction

    cassette = Cassette(protocol="chat")
    cassette.interactions = [
        Interaction(
            index=0,
            request={
                "method": "POST",
                "path": "/v1/chat/completions",
                "query": {},
                "headers": {},
                "body": {"prompt": "first", "request_id": "req-a", "timestamp": 1},
            },
            response={"status": 200, "headers": {"content-type": "application/json"}, "body_json": {"turn": "first"}},
        ),
        Interaction(
            index=1,
            request={
                "method": "POST",
                "path": "/v1/chat/completions",
                "query": {},
                "headers": {},
                "body": {"prompt": "second", "request_id": "req-b", "timestamp": 2},
            },
            response={"status": 200, "headers": {"content-type": "application/json"}, "body_json": {"turn": "second"}},
        ),
    ]
    cassette_path = tmp_path / "keyed.jsonl"
    cassette.save(cassette_path)

    with replay_server(
        cassette_path,
        mode="replay",
        match_mode="key",
        faults={0: {"status": 429, "body": {"error": {"message": "rate limited"}}}},
    ) as srv:
        s_fault, _, b_fault = _post_json(
            f"{srv.base_url}/chat/completions",
            {"prompt": "first", "request_id": "different-1", "timestamp": 999},
        )
        s_second, _, b_second = _post_json(
            f"{srv.base_url}/chat/completions",
            {"prompt": "second", "request_id": "different-2", "timestamp": 1000},
        )
        s_first, _, b_first = _post_json(
            f"{srv.base_url}/chat/completions",
            {"prompt": "first", "request_id": "different-3", "timestamp": 1001},
        )
    assert s_fault == 429 and json.loads(b_fault)["error"]["message"] == "rate limited"
    assert s_second == 200 and json.loads(b_second) == {"turn": "second"}
    assert s_first == 200 and json.loads(b_first) == {"turn": "first"}


def test_load_rejects_malformed_cassette(tmp_path):
    bad_path = tmp_path / "bad.jsonl"
    bad_path.write_text('{"type": "interaction"}\n', encoding="utf-8")
    with pytest.raises(ProtocolError, match="Unsupported cassette metadata header"):
        Cassette.load(bad_path)


def test_repository_cassettes_are_valid_and_scrubbed():
    cassette_dir = PROJECT / "tests/cassettes"
    cassettes = sorted(cassette_dir.rglob("*.jsonl"))
    assert cassettes, "Expected starter golden cassettes under tests/cassettes/"
    for path in cassettes:
        loaded = Cassette.load(path)
        assert loaded.interactions, f"Empty cassette: {path}"
        assert scan_cassette_secrets(path) == []


def test_cassette_derived_builders_match_committed_protocol_signatures():
    from scripts.verify_cassettes import (
        _check_protocol_completeness,
        compare_protocol_signatures,
        extract_response_signature,
    )
    from tests.support.replay import (
        chat_json_response,
        chat_sse_chunks,
        responses_sse_events,
    )

    chat_json_cassette = Cassette.load(PROJECT / "tests/cassettes/agents/liteagent_shell_roundtrip.jsonl")
    golden_chat_json = extract_response_signature("chat", chat_json_cassette.interactions[1].response)
    built_chat_json = {
        "status": 200,
        "headers": {"content-type": "application/json"},
        "body_json": chat_json_response(message={"role": "assistant", "content": "ok"}),
    }
    assert compare_protocol_signatures(golden_chat_json, extract_response_signature("chat", built_chat_json)) == {
        "status": "ok",
        "issues": [],
    }

    chat_sse_cassette = Cassette.load(PROJECT / "tests/cassettes/gateways/chat_tool_roundtrip.jsonl")
    golden_chat_sse = extract_response_signature("chat", chat_sse_cassette.interactions[1].response)
    built_chat_sse = {
        "status": 200,
        "headers": {"content-type": "text/event-stream"},
        "sse_chunks": chat_sse_chunks(
            chat_json_response(
                message={
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "shell", "arguments": "{}"}}],
                },
                finish_reason="tool_calls",
            )
        ),
    }
    assert compare_protocol_signatures(golden_chat_sse, extract_response_signature("chat", built_chat_sse)) == {
        "status": "ok",
        "issues": [],
    }

    responses_cassette = Cassette.load(PROJECT / "tests/cassettes/gateways/responses_tool_roundtrip.jsonl")
    golden_resp_msg = extract_response_signature("responses", responses_cassette.interactions[1].response)
    built_resp_msg = {
        "status": 200,
        "headers": {"content-type": "text/event-stream"},
        "sse_chunks": responses_sse_events(text="ok"),
    }
    assert compare_protocol_signatures(golden_resp_msg, extract_response_signature("responses", built_resp_msg)) == {
        "status": "ok",
        "issues": [],
    }

    built_resp_call_sig = extract_response_signature(
        "responses",
        {
            "status": 200,
            "headers": {"content-type": "text/event-stream"},
            "sse_chunks": responses_sse_events(call=("exec_command", {"cmd": "pwd"})),
        },
    )
    assert _check_protocol_completeness("responses", built_resp_call_sig) == []
    assert set(built_resp_call_sig["event_types"]) == {
        "response.created",
        "response.output_item.done",
        "response.completed",
    }
    assert built_resp_call_sig["usage_keys"] == golden_resp_msg["usage_keys"]


def test_dynamic_replay_server_serves_cassette_templates_and_faults(monkeypatch):
    from tests.support.replay import chat_json_response, dynamic_replay_server

    monkeypatch.setenv("CI", "true")
    seen_auth = []

    def respond(req):
        seen_auth.append(req.raw_headers.get("Authorization"))
        return {
            "status": 200,
            "headers": {"content-type": "application/json"},
            "body_json": chat_json_response(
                message={"role": "assistant", "content": req.body["prompt"]},
                model="dyn-test",
            ),
        }

    with dynamic_replay_server(
        respond,
        host="0.0.0.0",
        faults={0: {"status": 502, "body": {"error": {"message": "upstream fault"}}}},
    ) as srv:
        assert srv.base_url.startswith("http://127.0.0.1:")
        s0, _, b0 = _post_json(f"{srv.base_url}/chat/completions", {"prompt": "first"})
        s1, _, b1 = _post_json(
            f"{srv.base_url}/chat/completions",
            {"prompt": "second"},
            headers={"Authorization": "Bearer dyn-token"},
        )
    assert s0 == 502 and json.loads(b0)["error"]["message"] == "upstream fault"
    assert s1 == 200 and json.loads(b1)["choices"][0]["message"]["content"] == "second"
    assert seen_auth == ["Bearer dyn-token"]
    assert len(srv.requests) == 2


def test_shared_providers_use_replay_protocol_shapes():
    from scripts.verify_cassettes import _check_protocol_completeness, extract_response_signature
    from tests.support.codex_provider import events as codex_events
    from tests.support.codex_provider import provider as codex_provider
    from tests.support.liteagent_http import provider as liteagent_provider
    from tests.support.replay import split_sse_frames

    observed_auth = []
    with liteagent_provider(
        observe_headers=lambda h: observed_auth.append(h["Authorization"]),
    ) as (cfg, reqs):
        status, headers, raw = _post_json(
            f"{cfg['base_url']}/chat/completions",
            {"messages": [{"role": "user", "content": "hi"}], "stream": True},
            headers={"Authorization": "Bearer test-auth"},
        )
        assert status == 200 and "text/event-stream" in headers["content-type"]
        sig = extract_response_signature("chat", {"status": status, "sse_chunks": split_sse_frames(raw)})
        assert _check_protocol_completeness("chat", sig) == []
    assert observed_auth == ["Bearer test-auth"] and len(reqs) == 1

    with codex_provider([codex_events("CODEX_OK")]) as (base_url, codex_reqs):
        status, _, raw = _post_json(f"{base_url}/responses", {"input": "hi"})
        assert status == 200
        sig = extract_response_signature("responses", {"status": status, "sse_chunks": split_sse_frames(raw)})
        assert _check_protocol_completeness("responses", sig) == []
        assert "CODEX_OK" in raw.decode("utf-8")
    assert len(codex_reqs) == 1
