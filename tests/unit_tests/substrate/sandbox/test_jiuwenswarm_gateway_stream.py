# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Trusted downstream SSE and bounded Worker settlement through real local HTTP."""

import http.client
import json
import socket
import threading
import time
import urllib.request
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO

import pytest

from corsi.adapters.worker.streaming import worker_gateway
from corsi.substrate.sandbox.gateways.chat import read_chat_stream
from tests.support.gateway_provider import body, server
from tests.support.liteagent_http import provider

USAGE = dict(prompt_tokens=4, completion_tokens=2, total_tokens=6)


@contextmanager
def incremental_provider(*, terminal=True, usage=True):
    release, finished = threading.Event(), threading.Event()
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):  # noqa: N802
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()

            def send(value):
                self.wfile.write(b"data: " + json.dumps(value).encode() + b"\n\n")
                self.wfile.flush()

            try:
                send(
                    dict(
                        id="incremental",
                        model="local-model",
                        choices=[dict(index=0, delta=dict(content="EARLY_TOKEN"), finish_reason=None)],
                    )
                )
                assert release.wait(5), "Test did not release the upstream terminal"
                send(dict(choices=[dict(index=0, delta={}, finish_reason="stop")]))
                if usage:
                    send(dict(choices=[], usage=USAGE))
                if terminal:
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
            except OSError:
                pass
            finally:
                finished.set()

    service = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=service.serve_forever, kwargs=dict(poll_interval=0.01), daemon=True)
    thread.start()
    try:
        yield (
            dict(
                api_key="local-provider-only",
                base_url=f"http://127.0.0.1:{service.server_port}/v1",
                model_name="local-model",
                max_tokens=512,
            ),
            requests,
            release,
            finished,
        )
    finally:
        release.set()
        service.shutdown()
        thread.join(timeout=2)
        service.server_close()


def open_stream(url, **overrides):
    data = body(stream=True, stream_options=dict(include_usage=True), **overrides)
    return urllib.request.urlopen(
        urllib.request.Request(
            f"{url}/v1/chat/completions",
            json.dumps(data).encode(),
            {"Content-Type": "application/json"},
        ),
        timeout=2,
    )


def first_event(response):
    line = response.readline()
    assert b"EARLY_TOKEN" in line
    assert response.readline() == b"\n"
    return line + b"\n"


def test_downstream_first_delta_precedes_upstream_terminal_and_is_counted_once(tmp_path):
    with (
        incremental_provider() as (llm, requests, release, _),
        server(tmp_path, llm) as (gateway, url),
    ):
        gateway.config.update(upstream_stream=True, downstream_sse=True)
        with open_stream(url) as response:
            assert response.headers["Content-Type"] == "text/event-stream"
            prefix = first_event(response)
            assert not release.is_set() and gateway.audit["records"][0]["error"] == "incomplete model request"
            release.set()
            result = read_chat_stream(BytesIO(prefix + response.read()), 1)
        assert result["choices"][0]["message"]["content"] == "EARLY_TOKEN"
        assert result["usage"] == USAGE
        assert len(requests) == len(gateway.audit["records"]) == 1
        assert gateway.audit["records"][0]["error"] is None
        assert requests[0]["stream_options"] == dict(include_usage=True)


@pytest.mark.parametrize(
    "options",
    [
        None,
        {"include_usage": False},
        {"include_usage": True, "route": "outside"},
    ],
)
def test_downstream_stream_options_fail_closed_without_dispatch(tmp_path, options):
    with provider() as (llm, requests), server(tmp_path, llm) as (gateway, url):
        gateway.config.update(upstream_stream=True, downstream_sse=True)
        data = body(stream=True, stream_options=options)
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(urllib.request.Request(f"{url}/v1/chat/completions", json.dumps(data).encode()))
        assert error.value.code == 403 and requests == [] and gateway.audit["records"] == []


@pytest.mark.parametrize("terminal,usage", [(False, True), (True, False)])
def test_incomplete_downstream_stream_has_error_and_no_done(tmp_path, terminal, usage):
    with (
        incremental_provider(terminal=terminal, usage=usage) as (llm, _, release, _),
        server(tmp_path, llm) as (gateway, url),
    ):
        gateway.config.update(upstream_stream=True, downstream_sse=True)
        with open_stream(url) as response:
            prefix = first_event(response)
            release.set()
            raw = prefix + response.read()
        assert b"event: error" in raw and b"[DONE]" not in raw
        assert gateway.audit["records"][0]["usage"] == (USAGE if usage else None)
        assert gateway.audit["records"][0]["error"] and gateway.audit["stopped"]


def test_downstream_http_failure_stays_json_before_stream_headers(tmp_path):
    with (
        provider(failures=1, failure_status=401) as (llm, requests),
        server(tmp_path, llm) as (gateway, url),
    ):
        gateway.config.update(upstream_stream=True, downstream_sse=True)
        with pytest.raises(urllib.error.HTTPError) as error:
            open_stream(url)
        assert error.value.code == 401 and error.value.headers["Content-Type"] == "application/json"
        assert b"gateway_error" in error.value.read()
        assert len(requests) == 1 and gateway.audit["records"][0]["error"] == "Model HTTP 401"


def test_pinned_probe_disabled_controls_cannot_override_trusted_reasoning(tmp_path):
    from tests.support.gateway_provider import call

    with provider() as (llm, requests), server(tmp_path, llm, max_calls=2) as (gateway, url):
        gateway.config.update(upstream_stream=True, downstream_sse=True)
        call(
            url,
            body(
                stream=False,
                thinking={"type": "disabled"},
                enable_thinking=False,
                reasoning={"enabled": False},
            ),
        )
        with open_stream(url) as response:
            assert read_chat_stream(response, 1)["usage"] == USAGE
        assert len(requests) == len(gateway.audit["records"]) == 2
        assert not gateway.audit["stopped"]
        assert all(
            request["reasoning_effort"] == "high"
            and not ({"thinking", "enable_thinking", "reasoning"} & request.keys())
            for request in requests
        )


@pytest.mark.parametrize(
    "control,enabled",
    [
        ({"thinking": {"type": "disabled"}}, False),
        ({"thinking": {"type": "enabled"}}, True),
        ({"reasoning": {"enabled": False, "effort": "none"}}, True),
    ],
)
def test_native_probe_controls_are_narrow_and_disabled_on_default_gateway(tmp_path, control, enabled):
    from tests.support.gateway_provider import call

    with provider() as (llm, requests), server(tmp_path, llm) as (gateway, url):
        gateway.config.update(downstream_sse=enabled)
        with pytest.raises(urllib.error.HTTPError) as error:
            call(url, body(**control))
        assert error.value.code == 403 and requests == [] and gateway.audit["records"] == []


def disconnect(response):
    response.fp.raw._sock.shutdown(socket.SHUT_RDWR)
    response.close()


def test_worker_disconnect_settles_usage_before_returning_audit():
    with incremental_provider() as (llm, requests, release, finished):
        with worker_gateway(llm, 1, 3, downstream_sse=True, settlement_timeout=1) as (
            routed,
            audit,
        ):
            response = open_stream(routed["base_url"].removesuffix("/v1"))
            first_event(response)
            disconnect(response)
            timer = threading.Timer(0.05, release.set)
            timer.start()
        timer.join()
        assert finished.wait(1) and len(requests) == 1
        assert audit["settlement_complete"] and audit["settlement_pending"] == 0
        assert audit["records"][0]["usage"] == USAGE and audit["records"][0]["error"] is None


def test_worker_settlement_timeout_freezes_unknown_audit_without_waiting_for_provider():
    with incremental_provider() as (llm, requests, release, finished):
        started = time.monotonic()
        with worker_gateway(llm, 1, 3, downstream_sse=True, settlement_timeout=0.05) as (
            routed,
            audit,
        ):
            response = open_stream(routed["base_url"].removesuffix("/v1"))
            first_event(response)
            disconnect(response)
        assert time.monotonic() - started < 1 and not release.is_set()
        assert audit["settlement_complete"] is False and audit["settlement_pending"] == 1
        assert audit["records"][0]["usage"] is None and audit["records"][0]["error_kind"] == "unsettled"
        frozen = json.dumps(audit, sort_keys=True)
        release.set()
        assert finished.wait(1) and len(requests) == 1
        assert json.dumps(audit, sort_keys=True) == frozen


def test_settlement_between_dispatch_guard_and_post_never_reconnects_or_changes_audit(tmp_path, monkeypatch):
    from corsi.substrate.sandbox.gateways.chat import Gateway

    entered, release = threading.Event(), threading.Event()
    responses, errors = [], []
    original = http.client.HTTPConnection

    class PausedConnection(original):
        def request(self, *args, **kwargs):
            # _invoke has already connected and passed its final closing guard.
            entered.set()
            assert release.wait(3), "Test did not release the paused POST"
            return super().request(*args, **kwargs)

    monkeypatch.setattr(http.client, "HTTPConnection", PausedConnection)
    with provider() as (llm, requests):
        gateway = Gateway(dict(llm=llm, max_calls=1, timeout=3), tmp_path / "audit.json")

        def invoke():
            try:
                responses.append(gateway.invoke(body()))
            except BaseException as error:
                errors.append(error)

        thread = threading.Thread(target=invoke, daemon=True)
        thread.start()
        try:
            assert entered.wait(2), "Gateway did not reach the POST barrier"
            gateway.settle(0.01)
            assert gateway.audit["records"][0]["error_kind"] == "unsettled"
            frozen = json.dumps(gateway.audit, sort_keys=True)
        finally:
            release.set()
            thread.join(timeout=2)
        assert not thread.is_alive() and not errors
        assert responses[0][0] == 502
        assert requests == []
        assert json.dumps(gateway.audit, sort_keys=True) == frozen
