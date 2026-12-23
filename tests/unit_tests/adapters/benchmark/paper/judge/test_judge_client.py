# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Judge client, usage accounting (B1 / PAPER-V17 judge side), cache, HTTP transport."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.error import HTTPError

import pytest

from corsi.adapters.benchmark.paper.judge.cache import JudgeCache
from corsi.adapters.benchmark.paper.judge.client import (
    DEFAULT_MAX_TOKENS,
    JudgeOutputError,
    JudgeTimeout,
    JudgeTransportError,
    JudgeTruncated,
    OpenAICompatJudge,
    add_usage,
    attempt_usage,
    billed_usage,
    empty_usage,
    run_attempts,
    token_usage,
    unknown_attempt,
    validate_usage,
)
from corsi.adapters.benchmark.paper.judge.pairwise import (
    RUBRIC_V1,
    build_messages,
    parse_judgment,
)

pytestmark = pytest.mark.unit


def test_usage_meter_accounting_and_cache_skips():
    assert DEFAULT_MAX_TOKENS == 32000
    u = add_usage(empty_usage(), unknown_attempt())
    u = add_usage(u, attempt_usage(120, 30, None))
    assert u == {
        "input_tokens": 120,
        "output_tokens": 30,
        "cache_tokens": 0,
        "requests": 2,
        "n_unknown": 1,
        "cache_unknown": 2,
    }
    validate_usage(u)
    m = add_usage(add_usage(empty_usage(), attempt_usage(100, 10, 40)), attempt_usage(50, 5, 0))
    t = token_usage(m, provider="p", model="m")
    assert t == {
        "provider": "p",
        "model": "m",
        "usage": {
            "input_tokens": 150,
            "output_tokens": 15,
            "cache_write_tokens": 0,
            "cache_read_tokens": 40,
        },
        "complete": True,
        "call_count": 2,
        "granularity": "aggregate",
    }
    t2 = token_usage(add_usage(m, unknown_attempt()), provider="p", model="m")
    assert t2["complete"] is False and "cache_read_tokens" not in t2["usage"]
    assert t2["usage"]["input_tokens"] == 150 and t2["call_count"] == 3
    single = add_usage(empty_usage(), attempt_usage(10, 1, 0))
    assert billed_usage([{"usage": single, "cache_hit": True}, {"usage": single, "cache_hit": False}]) == single
    for bad in (
        {**empty_usage(), "input_tokens": -1},
        {**empty_usage(), "input_tokens": "unknown"},
        {**empty_usage(), "n_unknown": 1},
        {"input_tokens": 0},
    ):
        with pytest.raises(ValueError):
            validate_usage(bad)


class _Scripted:
    model = "scripted"

    def __init__(self, *steps):
        self.steps, self.seen = list(steps), []

    def complete(self, messages, timeout):
        self.seen.append(messages)
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


def _run(client, **kw):
    def parse(text):
        if text != "ok":
            raise JudgeOutputError("bad")
        return text

    return run_attempts(
        client,
        lambda repair: [{"role": "user", "content": "q" + repair}],
        parse,
        max_attempts=kw.pop("max_attempts", 3),
        timeout=1,
        backoff_s=0,
        **kw,
    )


def test_run_attempts_mixed_failures_and_transport_error():
    c = _Scripted(
        JudgeTimeout("t"),
        JudgeTruncated("cut", attempt_usage(5, 7, 0)),
        ("ok", attempt_usage(3, 1, 0)),
    )
    r = _run(c)
    assert (r["status"], r["attempts"], r["verdict"]) == ("ok", 3, "ok")
    assert r["usage"]["input_tokens"] == 8 and r["usage"]["output_tokens"] == 8
    assert (r["usage"]["requests"], r["usage"]["n_unknown"]) == (3, 1)
    assert len(r["attempt_errors"]) == 2
    t = _run(_Scripted(JudgeTransportError("HTTP 400")), max_attempts=1)
    assert t["status"] == "invalid" and t["usage"] == empty_usage()


def test_cache_roundtrip_and_disabled(tmp_path):
    c = JudgeCache(tmp_path)
    assert c.get("ab" * 32) is None
    c.put("ab" * 32, {"x": 1, "cache_hit": False})
    assert c.get("ab" * 32) == {"x": 1, "cache_hit": True}
    off = JudgeCache(None)
    off.put("k", {"x": 1})
    assert off.get("k") is None


# ---------------------------------------------------------------- HTTP


class _Handler(BaseHTTPRequestHandler):
    mode = "ok"
    seen = []
    fail_first = 0

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _Handler.seen.append((self.path, self.headers.get("Authorization"), body))
        if _Handler.fail_first:
            _Handler.fail_first -= 1
            self.send_response(429)
            self.end_headers()
            return
        if _Handler.mode == "slow":
            time.sleep(2)
        content = json.dumps({"dimensions": {d: "B" for d in RUBRIC_V1}, "winner": "B", "rationale": "x"})
        out = {
            "choices": [
                {
                    "message": {"content": content},
                    "finish_reason": "length" if _Handler.mode == "length" else "stop",
                }
            ],
            "usage": {"prompt_tokens": 120, "completion_tokens": 30},
        }
        data = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def server_url():
    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/v1"
    srv.shutdown()


@pytest.fixture(autouse=True)
def _reset_handler():
    _Handler.mode, _Handler.seen, _Handler.fail_first = "ok", [], 0


def test_request_and_usage(server_url, monkeypatch):
    monkeypatch.setenv("PJ_TEST_KEY", "sk-test")
    j = OpenAICompatJudge("m1", base_url=server_url, api_key_env="PJ_TEST_KEY")
    text, usage = j.complete(build_messages("a", "b"), timeout=5)
    path, auth, body = _Handler.seen[0]
    assert path == "/v1/chat/completions"
    assert auth == "Bearer sk-test"
    assert (
        body["model"],
        body["temperature"],
        body["max_tokens"],
        body["response_format"]["type"],
    ) == ("m1", 0.0, 32000, "json_object")
    assert usage == {"input_tokens": 120, "output_tokens": 30, "cache_tokens": "unknown"}
    assert parse_judgment(text)[0] == "B"


def test_validate_usage_rejects_bad_counts():
    for bad in (
        {**empty_usage(), "input_tokens": -1},
        {**empty_usage(), "input_tokens": "unknown"},
        {**empty_usage(), "n_unknown": 1},
        {"input_tokens": 0},
    ):
        with pytest.raises(ValueError):
            validate_usage(bad)


def test_429_retried_and_exhausted_is_transport_error(server_url):
    _Handler.fail_first = 2
    sleeps = []
    j = OpenAICompatJudge("m1", base_url=server_url, transport_backoff_s=15, sleep=sleeps.append)
    _, usage = j.complete(build_messages("a", "b"), timeout=5)
    assert usage["input_tokens"] == 120 and sleeps == [15, 15] and len(_Handler.seen) == 3

    _Handler.seen.clear()
    _Handler.fail_first = 10
    j = OpenAICompatJudge("m1", base_url=server_url, transport_retries=1, sleep=lambda s: None)
    with pytest.raises(JudgeTransportError, match="HTTP 429") as caught:
        j.complete(build_messages("a", "b"), timeout=5)
    assert isinstance(caught.value.__cause__, HTTPError)
    assert caught.value.__cause__.code == 429
    assert len(_Handler.seen) == 2


def test_truncation_carries_usage(server_url):
    _Handler.mode = "length"
    with pytest.raises(JudgeTruncated) as e:
        OpenAICompatJudge("m1", base_url=server_url).complete(build_messages("a", "b"), timeout=5)
    assert e.value.usage["output_tokens"] == 30


def test_timeout_and_missing_base_url(server_url, monkeypatch):
    _Handler.mode = "slow"
    with pytest.raises(JudgeTimeout):
        OpenAICompatJudge("m1", base_url=server_url).complete(build_messages("a", "b"), timeout=0.3)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_BASE", raising=False)
    with pytest.raises(ValueError):
        OpenAICompatJudge("m1")
