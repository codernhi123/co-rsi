# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline replay E2E tests for EgressProxyServer, anti-CVE protections, and ObservationStream audit."""

from __future__ import annotations

import base64
import http.client
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from corsi.substrate.sandbox.egress import EgressProxyServer, SecretBinding
from corsi.substrate.telemetry.observation_stream import ObservationStream
from tests.support.paths import PROJECT
from tests.support.replay import replay_server

pytestmark = pytest.mark.replay_e2e
CASSETTE = PROJECT / "tests/cassettes/gateways/chat_tool_roundtrip.jsonl"


class _RecordingUpstream:
    """Minimal local HTTP server for anti-CVE redirect and secret-echo boundary tests."""

    def __init__(self, handler_fn) -> None:
        self.requests: list[dict[str, object]] = []
        self._lock = threading.Lock()
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def _serve(self, method: str) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                body = self.rfile.read(length) if length > 0 else b""
                headers_ci = {k.lower(): v for k, v in self.headers.items()}
                record = {
                    "method": method,
                    "path": self.path,
                    "headers_ci": headers_ci,
                    "body": body,
                }
                with parent._lock:
                    parent.requests.append(record)
                status, resp_headers, resp_body = handler_fn(record)
                self.send_response(status)
                for k, v in resp_headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(resp_body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(resp_body)

            def do_GET(self) -> None:
                self._serve("GET")

            def do_POST(self) -> None:
                self._serve("POST")

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    def __enter__(self) -> _RecordingUpstream:
        self._thread.start()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)


def _proxy_request(
    proxy_port: int,
    method: str,
    target_url: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    use_absolute_uri: bool = False,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", proxy_port, timeout=10.0)
    req_headers = dict(headers or {})
    if use_absolute_uri:
        req_path = target_url
    else:
        req_path = "/v1/chat/completions"
        req_headers["X-Corsi-Target-Url"] = target_url
    try:
        conn.request(method, req_path, body=body, headers=req_headers)
        resp = conn.getresponse()
        resp_body = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, resp_body
    finally:
        conn.close()


def test_egress_proxy_replay_cassette_injection_and_observation_audit(tmp_path: Path) -> None:
    secret = "sk-replay-e2e-secret-9999"
    event_log = ObservationStream(tmp_path / "obs", "run-replay-egress")
    with replay_server(CASSETTE) as upstream_replay:
        port = int(upstream_replay.root_url.split(":")[-1])
        binding = SecretBinding(
            secret_id="openai",
            lower_fqdn="127.0.0.1",
            scheme_port=("http", port),
            inject_target="header",
            secret_value=secret,
        )
        with EgressProxyServer(
            bindings=[binding],
            allowed_domains=["127.0.0.1"],
            allow_loopback_upstream=True,
            event_log=event_log,
        ) as proxy:
            payload = json.dumps(
                {
                    "messages": [{"role": "user", "content": "Edit editable.txt and return 42"}],
                    "model": "replay-chat-fixture",
                    "stream": True,
                }
            ).encode("utf-8")
            status, _, body = _proxy_request(
                proxy.port,
                "POST",
                f"http://127.0.0.1:{port}/v1/chat/completions",
                headers={
                    "Content-Type": "application/json",
                    "X-Corsi-Secret-Id": "openai",
                    "X-Corsi-Inject-Target": "header",
                    "X-Corsi-Command-Id": "cmd-replay-ok",
                },
                body=payload,
            )
            assert status == 200
            text = body.decode("utf-8")
            assert "call_write_1" in text
            assert secret not in text

            blk_status, _, _ = _proxy_request(
                proxy.port,
                "GET",
                "http://169.254.169.254/latest/meta-data/",
                headers={"X-Corsi-Command-Id": "cmd-replay-blk"},
            )
            assert blk_status == 403

            records, _ = event_log.read_after(limit=100)
            ok_events = [r for r in records if r.get("command_id") == "cmd-replay-ok"]
            assert len(ok_events) == 1 and ok_events[0]["kind"] == "egress_request"
            assert ok_events[0]["payload"]["status"] == 200
            blk_events = [r for r in records if r.get("command_id") == "cmd-replay-blk"]
            assert len(blk_events) == 1 and blk_events[0]["kind"] == "egress_blocked"
            assert blk_events[0]["payload"]["blocked_reason"] == "imds_or_private_network"


def test_egress_proxy_anti_cve_4_tuple_redirects_redaction_and_imds() -> None:
    secret = "sk-live-secret-alpha-9999"
    b64_secret = base64.b64encode(secret.encode("utf-8")).decode("ascii")

    with _RecordingUpstream(
        lambda req: (200, {}, json.dumps({"headers": req["headers_ci"]}).encode("utf-8"))
    ) as target_b:

        def handle_a(req: dict[str, object]) -> tuple[int, dict[str, str], bytes]:
            path = str(req["path"])
            if path.startswith("/cross"):
                return (302, {"Location": f"http://127.0.0.1:{target_b.port}/landed"}, b"redirect")
            if path.startswith("/same"):
                return (302, {"Location": "/final"}, b"redirect")
            if path.startswith("/bounce-imds"):
                return (302, {"Location": "http://169.254.169.254/latest/meta-data/"}, b"")
            return (
                200,
                {"X-Echo-Secret": secret},
                f"body_raw={secret} body_b64={b64_secret}".encode(),
            )

        with _RecordingUpstream(handle_a) as target_a:
            bindings = [
                SecretBinding("openai", "127.0.0.1", ("http", target_a.port), "header", secret),
                SecretBinding("qkey", "127.0.0.1", ("http", target_a.port), "query", secret, query_param="token"),
                SecretBinding("openai-prod", "api.openai.com", ("https", 443), "header", secret),
            ]
            with EgressProxyServer(
                bindings=bindings,
                allowed_domains=["127.0.0.1", "api.openai.com"],
                allow_loopback_upstream=True,
            ) as proxy:
                # 1. Valid 4-tuple header injection + reverse redaction (headers & raw/base64 body)
                s1, h1, b1 = _proxy_request(
                    proxy.port,
                    "GET",
                    f"http://127.0.0.1:{target_a.port}/echo",
                    headers={"X-Corsi-Secret-Id": "openai", "X-Corsi-Command-Id": "cmd-001"},
                )
                assert s1 == 200
                assert target_a.requests[-1]["headers_ci"]["authorization"] == f"Bearer {secret}"
                assert h1["x-echo-secret"] == "[REDACTED]"
                assert b1.decode("utf-8") == "body_raw=[REDACTED] body_b64=[REDACTED]"

                # 2. Absolute URI + query secret injection
                s2, _, _ = _proxy_request(
                    proxy.port,
                    "GET",
                    f"http://127.0.0.1:{target_a.port}/search",
                    headers={
                        "X-Corsi-Secret-Id": "qkey",
                        "X-Corsi-Inject-Target": "query",
                        "X-Corsi-Command-Id": "cmd-002",
                    },
                    use_absolute_uri=True,
                )
                assert s2 == 200 and f"token={secret}" in str(target_a.requests[-1]["path"])

                # 3. CVE-2026-105570: trailing-dot / wrong host & wrong scheme/port -> 403 ErrSecretLeak
                for idx, url, sid in (  # test-lint: allow-loop (checks CVE-2026-105570 variants on shared live proxy)
                    (1, f"http://API.OPENAI.COM.:{target_a.port}/v1/chat", "openai"),
                    (2, "http://API.OPENAI.COM./v1/chat", "openai-prod"),
                ):
                    st, _, rb = _proxy_request(
                        proxy.port,
                        "GET",
                        url,
                        headers={"X-Corsi-Secret-Id": sid, "X-Corsi-Command-Id": f"cmd-cve-{idx}"},
                    )
                    assert st == 403 and json.loads(rb)["error"] == "ErrSecretLeak"

                # 4. CVE-2026-136998: cross-origin redirect strips credentials; same-origin preserves
                sc, _, _ = _proxy_request(
                    proxy.port,
                    "GET",
                    f"http://127.0.0.1:{target_a.port}/cross",
                    headers={"X-Corsi-Secret-Id": "openai", "Cookie": "session=secret-cookie"},
                )
                assert sc == 200
                assert "authorization" not in target_b.requests[0]["headers_ci"]
                assert "cookie" not in target_b.requests[0]["headers_ci"]
                assert proxy.audit_records[-1]["stripped_credentials"] is True

                ss, _, _ = _proxy_request(
                    proxy.port,
                    "GET",
                    f"http://127.0.0.1:{target_a.port}/same",
                    headers={"X-Corsi-Secret-Id": "openai", "Cookie": "session=keep-me"},
                )
                assert ss == 200
                assert target_a.requests[-1]["headers_ci"]["cookie"] == "session=keep-me"
                assert proxy.audit_records[-1]["stripped_credentials"] is False

                # 5. Redirect to IMDS blocked -> 403 imds_or_private_network
                si, _, bi = _proxy_request(proxy.port, "GET", f"http://127.0.0.1:{target_a.port}/bounce-imds")
                assert si == 403 and json.loads(bi)["blocked_reason"] == "imds_or_private_network"
