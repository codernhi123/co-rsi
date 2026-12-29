# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""External request authority, independent of candidate traces and preferences."""

import hashlib
import http.client
import json
import urllib.request

import pytest

from corsi.substrate.sandbox.gateways.chat import Gateway
from tests.support.gateway_provider import body, call, server
from tests.support.replay import Cassette, Interaction, replay_server


def _chat_replay(tmp_path, transform=None, *, count=1, name="chat.jsonl", statuses=None):
    answer = {
        "id": "local-test",
        "object": "chat.completion",
        "created": 1,
        "model": "local-test",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "42"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
    }
    if transform is not None:
        transform(answer)
    cassette = Cassette(
        protocol="chat",
        interactions=[
            Interaction(
                index=idx,
                request={"method": "POST", "path": "/v1/chat/completions", "query": {}, "headers": {}, "body": {}},
                response={
                    "status": statuses[idx] if statuses else 200,
                    "headers": {"content-type": "application/json"},
                    "body_json": answer if not statuses or statuses[idx] == 200 else {"error": {"type": "rate_limit"}},
                },
            )
            for idx in range(count)
        ],
    )
    path = tmp_path / name
    cassette.save(path)
    return replay_server(path, mode="replay")


@pytest.mark.parametrize(
    "fault,kind,stage,network_error",
    [
        ("timeout", "timeout", "response_headers", "timeout"),
        ("connection", "transport", "request", "connection_refused"),
        ("json", "invalid_json", "response_json", None),
    ],
)
def test_transport_diagnostics_are_safe_and_usage_remains_unknown(
    tmp_path, monkeypatch, fault, kind, stage, network_error
):
    secret = "gateway-diagnostic-secret"

    class Response:
        status = 200

        @staticmethod
        def read(limit):
            return ("not JSON " + secret).encode()

    class Connection:
        def __init__(self, *args, **kwargs):
            pass

        @staticmethod
        def request(*args):
            if fault == "connection":
                raise ConnectionRefusedError(111, secret)

        @staticmethod
        def getresponse():
            if fault == "timeout":
                raise TimeoutError(secret)
            return Response()

        def close(self):
            pass

    monkeypatch.setattr(http.client, "HTTPConnection", Connection)
    gateway = Gateway(
        dict(
            llm=dict(
                model_name="fixed",
                max_tokens=512,
                api_key=secret,
                base_url=f"http://user:{secret}@unused.invalid:8080/v1/?token={secret}",
            ),
            max_calls=3,
            timeout=10,
        ),
        tmp_path / "audit.json",
    )
    status, response = gateway.invoke(body())
    record = gateway.audit["records"][0]
    assert status == 502 and gateway.audit["stopped"]
    route = b"http://unused.invalid:8080/v1/chat/completions"
    assert record["request_audit"]["upstream_endpoint_sha256"] == hashlib.sha256(route).hexdigest()
    assert record["usage"] is None and record["error_kind"] == kind and record["error_stage"] == stage
    assert record["elapsed_ms"] >= 0
    assert record.get("network_error_type") == network_error
    if fault == "connection":
        assert record["network_errno"] == 111
    if fault == "json":
        assert record["status_code"] == 200
    assert secret not in json.dumps(gateway.audit) and secret.encode() not in response
    with pytest.raises(ValueError):
        gateway.invoke(body())
    assert len(gateway.audit["records"]) == 1


@pytest.mark.parametrize("interactive,budget,statuses", [(True, 2, [429, 200]), (False, 2, [429]), (True, 1, [429])])
def test_local_rate_limit_retry_requires_tools_and_budget(tmp_path, interactive, budget, statuses):
    import asyncio

    import httpx

    from corsi.substrate.sandbox.gateways.local import run_chat_task

    async def execute(*args, model_address, task_token, settle_model):
        async with httpx.AsyncClient(trust_env=False, timeout=10) as client:
            response = await client.post(
                model_address + "/chat/completions",
                headers={"Authorization": f"Bearer {task_token}"},
                json=body(),
            )
        assert response.status_code == statuses[-1]
        audit, cancelled = await settle_model()
        assert cancelled is None and audit["settlement_complete"] and not audit["violations"]
        return audit["records"]

    with _chat_replay(tmp_path, count=2, statuses=(429, 200)) as upstream:
        config = dict(llm=upstream.llm_config(), max_calls=budget, runtime_tools={} if interactive else None)
        records = asyncio.run(run_chat_task(execute, tmp_path, "fixture", tmp_path, config))
        assert [record["status_code"] for record in records] == statuses
        assert len(upstream.requests) == len(statuses)
        assert upstream.requests[0]["body"] == upstream.requests[-1]["body"]


@pytest.mark.parametrize("base_url", ["http:///v1", "file://invalid/v1"])
def test_invalid_route_rejected_before_connect(tmp_path, monkeypatch, base_url):
    def unexpected(*args, **kwargs):
        pytest.fail("Invalid route reached the network")

    monkeypatch.setattr(http.client, "HTTPConnection", unexpected)
    with server(tmp_path, dict(api_key="fixture", base_url=base_url)) as (gateway, _):
        assert gateway.invoke(body())[0] == 502
        record = gateway.audit["records"][0]
        assert record["error_kind"] == "invalid_response"
        assert "upstream_endpoint_sha256" not in record["request_audit"]


def test_gateway_forces_model_options_meters_and_caps_requests(tmp_path):
    with _chat_replay(tmp_path) as upstream, server(tmp_path, upstream.llm_config()) as (gateway, url):
        llm = upstream.llm_config()
        call(url, body())
        assert len(upstream.requests) == 1
        sent = upstream.requests[0]["body"]
        audit = gateway.audit["records"][0]["request_audit"]
        endpoint = llm["base_url"].rstrip("/") + "/chat/completions"
        assert audit["upstream_endpoint_sha256"] == hashlib.sha256(endpoint.encode()).hexdigest()
        assert llm["base_url"] not in json.dumps(gateway.audit)
        assert sent["model"] == "fixed-task" and sent["max_tokens"] == 512
        assert sent["reasoning_effort"] == "high"
        with pytest.raises(urllib.error.HTTPError) as error:
            call(url, body())
        assert error.value.code == 403 and len(upstream.requests) == 1
        audit = json.loads((tmp_path / "audit.json").read_bytes())
        assert audit["records"][0]["usage"] == dict(prompt_tokens=4, completion_tokens=2, total_tokens=6)
        assert audit["violations"] and audit["stopped"]
        assert llm["api_key"] not in json.dumps(audit)


@pytest.mark.parametrize(
    "finish, metered, budget, expected",
    [
        ("length", True, 3, 400),
        ("max_output_tokens", True, 3, 400),
        ("content_filter", True, 3, 403),
        ("length", False, 3, 403),
        ("length", True, 1, 403),
    ],
)
def test_stream_retry_after_generation_stop_keeps_original_usage(tmp_path, finish, metered, budget, expected):
    def transform(response):
        response["choices"][0]["finish_reason"] = finish
        if not metered:
            response.pop("usage")

    with (
        _chat_replay(tmp_path, transform=transform) as upstream,
        server(tmp_path, upstream.llm_config(), max_calls=budget) as (gateway, url),
    ):
        gateway.config["downstream_sse"] = True
        with pytest.raises(urllib.error.HTTPError) as first:
            call(url, body(stream=True))
        assert first.value.code == 502
        with pytest.raises(urllib.error.HTTPError) as retry:
            call(url, body(stream=True))
        audit = json.loads((tmp_path / "audit.json").read_bytes())
        assert audit["stopped"] and len(audit["records"]) == len(upstream.requests) == 1
        usage = audit["records"][0]["usage"]
        assert (usage["total_tokens"] == 6) if metered else (usage is None)
        assert retry.value.code == expected
        if expected == 403:
            assert audit["violations"]
        else:
            assert not audit["violations"]
            assert json.loads(retry.value.read())["error"]["type"] == "generation_limit"


@pytest.mark.parametrize("budget,enabled,expected", [(3, True, 200), (1, True, 403), (3, False, 403)])
def test_jiuwen_native_retry_after_rate_limit(tmp_path, budget, enabled, expected):
    from types import SimpleNamespace

    from corsi.adapters.target.local import LocalTarget
    from corsi.substrate.metering.external_usage import collect_usage
    from corsi.substrate.sandbox.audit import recovered_rate_limits

    with (
        _chat_replay(tmp_path, count=3, statuses=(429, 429, 200)) as upstream,
        server(tmp_path, upstream.llm_config(), max_calls=budget) as (gateway, url),
    ):
        gateway.config.update(allow_rate_limit_retry=enabled, downstream_sse=True)
        with pytest.raises(urllib.error.HTTPError) as first:
            call(url, body(stream=True))
        assert first.value.code == 429
        records = gateway.audit["records"]
        assert not recovered_rate_limits(records)
        if expected == 403:
            with pytest.raises(urllib.error.HTTPError) as blocked:
                call(url, body(stream=True))
            assert blocked.value.code == 403
            assert len(upstream.requests) == 1
            return
        with pytest.raises(urllib.error.HTTPError) as second:
            call(url, body(stream=True))
        assert second.value.code == 429
        call(url, body())
        assert [row["status_code"] for row in records] == [429, 429, 200]
        assert not gateway.audit["stopped"] and not gateway.audit["violations"]
        assert recovered_rate_limits(records) == {0, 1}
        usage = collect_usage(records)
        assert usage.llm_calls == 3 and usage.missing_usage_calls == 2 and usage.total_tokens == 6
        target = SimpleNamespace(config={"backend": "jiuwenswarm"})
        trace = [dict(type="trusted_model_gateway", records=records, violations=[])]
        assert LocalTarget._recovered_gateway_rate_limit(target, trace, usage)
        local = SimpleNamespace(config={"backend": "liteagent"})
        assert not LocalTarget._recovered_gateway_rate_limit(local, trace, usage)
        assert LocalTarget._recovered_gateway_rate_limit(local, trace, usage, interactive=True)
        audit = records[-1]["request_audit"]
        original = audit["upstream_endpoint_sha256"]
        audit["upstream_endpoint_sha256"] = "different"
        assert not LocalTarget._recovered_gateway_rate_limit(local, trace, usage, interactive=True)
        audit["upstream_endpoint_sha256"] = original
        records[-1]["request_audit"]["messages_sha256"] = "different"
        assert not recovered_rate_limits(records)
        assert not LocalTarget._recovered_gateway_rate_limit(target, trace, usage)


@pytest.mark.parametrize(
    ("first", "last", "valid"),
    [
        (None, None, False),
        (None, "a" * 64, False),
        ("a" * 64, None, False),
        ("", "", False),
        ("a" * 63, "a" * 63, False),
        ("g" * 64, "g" * 64, False),
        (42, 42, False),
        ("a" * 64, "b" * 64, False),
        ("a" * 64, "a" * 64, True),
    ],
)
def test_interactive_retry_requires_matching_endpoint_digests(first, last, valid):
    from types import SimpleNamespace

    from corsi.adapters.target.local import LocalTarget
    from corsi.substrate.metering.external_usage import collect_usage
    from corsi.substrate.sandbox.audit import recovered_rate_limits

    records = [
        dict(status_code=429, error="Model HTTP 429", retryable_rate_limit=True, usage=None),
        dict(status_code=200, finish_reason="stop", usage=dict(prompt_tokens=1, completion_tokens=1, total_tokens=2)),
    ]
    for row, endpoint in zip(records, (first, last), strict=True):
        request = dict(messages_sha256="d" * 64, tool_count=1)
        if endpoint is not None:
            request["upstream_endpoint_sha256"] = endpoint
        row.update(model="m", request_audit=request)
    trace = [dict(type="trusted_model_gateway", records=records, violations=[])]
    usage = collect_usage(records)
    local = SimpleNamespace(config={"backend": "liteagent"})
    assert LocalTarget._recovered_gateway_rate_limit(local, trace, usage, interactive=True) is valid
    if first is None and last is None:
        legacy = SimpleNamespace(config={"backend": "jiuwenswarm"})
        assert LocalTarget._recovered_gateway_rate_limit(legacy, trace, usage)
    assert recovered_rate_limits(records, require_endpoint=True) == ({0} if valid else set())


def test_provider_failure_stops_even_if_candidate_ignores_it(tmp_path):
    def transform(response):
        response["choices"][0]["finish_reason"] = "content_filter"

    with (
        _chat_replay(tmp_path, transform=transform) as upstream,
        server(tmp_path, upstream.llm_config(), max_calls=3) as (gateway, url),
    ):
        call(url, body())
        with pytest.raises(urllib.error.HTTPError):
            call(url, body())
        assert len(upstream.requests) == 1 and gateway.audit["records"][0]["error"]


@pytest.mark.parametrize(
    "reason,error",
    [
        ("unknown", "Model generation did not complete: unknown"),
        ("tool_calls", "Model finish reason contradicts completion"),
    ],
)
def test_gateway_rejects_invalid_terminal_with_unknown_usage(tmp_path, reason, error):
    def transform(response):
        response["choices"][0]["finish_reason"] = reason

    with _chat_replay(tmp_path, transform=transform) as upstream:
        gateway = Gateway(
            dict(llm=upstream.llm_config(), role="target", max_calls=2, timeout=5),
            tmp_path / "audit.json",
        )
        status, _ = gateway.invoke(body())

    assert status == 502 and gateway.audit["stopped"]
    assert len(upstream.requests) == 1
    (record,) = gateway.audit["records"]
    assert record["finish_reason"] == reason and record["error"] == error
    assert record["usage"]["total_tokens"] == 6
    assert record["terminal_usage"] is False


@pytest.mark.parametrize("data", [body(stream=True), body(base_url="http://outside")])
def test_unmetered_paths_and_request_modes_denied(tmp_path, data):
    with _chat_replay(tmp_path) as upstream, server(tmp_path, upstream.llm_config()) as (gateway, url):
        with pytest.raises(urllib.error.HTTPError):
            call(url, data)
        assert not upstream.requests and gateway.audit["violations"]


def test_shared_missing_usage_warns_without_resetting_call_limit(tmp_path):
    def transform(response):
        response.pop("usage")

    with (
        _chat_replay(tmp_path, transform=transform, count=2) as upstream,
        server(tmp_path, upstream.llm_config(), max_calls=2, warn_unknown_usage=True) as (gateway, url),
    ):
        call(url, body())
        call(url, body())
        assert len(upstream.requests) == 2 and not gateway.audit["stopped"]
        assert all(
            row["warning"] == "usage_unknown" and row["usage"] is None and row["error"] is None
            for row in gateway.audit["records"]
        )
        with pytest.raises(urllib.error.HTTPError):
            call(url, body())
        assert len(upstream.requests) == 2


def test_c_gateway_preserves_strict_unknown_usage_policy(tmp_path):
    def transform(response):
        response.pop("usage")

    with (
        _chat_replay(tmp_path, transform=transform) as upstream,
        server(tmp_path, upstream.llm_config(), max_calls=2) as (gateway, url),
    ):
        call(url, body())
        assert gateway.audit["stopped"]
        assert gateway.audit["records"][0]["usage"] is None
        with pytest.raises(urllib.error.HTTPError):
            call(url, body())
        assert len(upstream.requests) == 1


@pytest.mark.parametrize(
    "spent,delay,oversleep,expected",
    [(6, 0, 0, 200), (6, 2, 0, 200), (6, 2, 2, 429), (9, 1, 0, 429), (11, 0, 0, 429)],
)
def test_rate_limit_retry_shares_request_deadline(tmp_path, monkeypatch, spent, delay, oversleep, expected):
    from types import SimpleNamespace

    from corsi.substrate.sandbox.gateways import chat

    now = 100
    timeouts = []
    waits = []

    def wait(seconds):
        nonlocal now
        waits.append(seconds)
        now += seconds + oversleep
        return False

    class TimedConnection(http.client.HTTPConnection):
        def getresponse(self):
            timeouts.append(self.timeout)
            response = super().getresponse()
            if response.status == 429:
                read = response.read

                def timed_read(*args, **kwargs):
                    nonlocal now
                    data = read(*args, **kwargs)
                    now += spent
                    return data

                response.read = timed_read
            return response

    with (
        _chat_replay(tmp_path, count=2, statuses=(429, 200)) as upstream,
        server(tmp_path, upstream.llm_config(), max_calls=2) as (gateway, _),
    ):
        monkeypatch.setattr(chat, "time", SimpleNamespace(monotonic=lambda: now))
        monkeypatch.setattr(gateway._stop_event, "wait", wait)
        monkeypatch.setattr(http.client, "HTTPConnection", TimedConnection)
        gateway.config.update(allow_rate_limit_retry=True, rate_limit_backoff=(delay,), timeout=10)
        assert gateway.invoke(body())[0] == expected
        assert waits == ([delay] if spent + delay < 10 else [])
        assert timeouts == ([10, 10 - spent - delay] if expected == 200 else [10])
        assert len(gateway.audit["records"]) == len(upstream.requests) == len(timeouts)
        assert not gateway.audit["violations"]


def test_rate_limit_stop_wakes_backoff_without_redispatch(tmp_path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    waiting = threading.Event()
    with (
        _chat_replay(tmp_path, count=2, statuses=(429, 200)) as upstream,
        server(tmp_path, upstream.llm_config(), max_calls=2) as (gateway, _),
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        gateway.config.update(allow_rate_limit_retry=True, rate_limit_backoff=(16,), timeout=60)
        wait = gateway._stop_event.wait

        def signal_backoff(seconds):
            waiting.set()
            return wait(seconds)

        monkeypatch.setattr(gateway._stop_event, "wait", signal_backoff)
        result = pool.submit(gateway.invoke, body())
        try:
            assert waiting.wait(5)
        finally:
            audit = gateway.settle(1)
        assert result.result(timeout=2)[0] == 429
        assert audit["settlement_complete"] and not audit["violations"]
        assert len(upstream.requests) == len(audit["records"]) == 1
        assert audit["records"][0]["status_code"] == 429


@pytest.mark.parametrize("budget", [2, 3])
def test_jiuwen_gateway_retries_within_one_request(tmp_path, budget):
    from corsi.substrate.sandbox.audit import recovered_rate_limits

    def add_empty_metadata(answer):
        answer["choices"][0]["message"]["provider_specific_fields"] = {"refusal": None}

    with (
        _chat_replay(tmp_path, add_empty_metadata, count=3, statuses=(429, 429, 200)) as upstream,
        server(tmp_path, upstream.llm_config(), max_calls=budget) as (gateway, url),
    ):
        gateway.config.update(allow_rate_limit_retry=True, rate_limit_backoff=(0, 0), downstream_sse=True)
        if budget == 2:
            with pytest.raises(urllib.error.HTTPError) as rejected:
                call(url, body(stream=True))
            assert rejected.value.code == 429
        else:
            request = urllib.request.Request(
                f"{url}/v1/chat/completions",
                json.dumps(body(stream=True)).encode(),
                {"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(request, timeout=10) as response:
                stream = response.read()
            assert b"data: [DONE]" in stream and b"provider_specific_fields" not in stream
        records = gateway.audit["records"]
        assert len(upstream.requests) == len(records) == budget
        assert recovered_rate_limits(records) == ({0, 1} if budget == 3 else set())
