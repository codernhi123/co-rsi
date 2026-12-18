# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for shared multi-tenant EgressVaultServer and MeteringReceipt."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from corsi.substrate.sandbox.egress import (
    EgressVaultServer,
    SecretBinding,
    extract_usage_from_json,
    extract_usage_from_sse,
)

pytestmark = pytest.mark.unit


class _MockUpstreamState:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict[str, str], bytes]] = []
        self.secret = "sk-real-secret-upstream-token"


def _start_mock_upstream(state: _MockUpstreamState) -> ThreadingHTTPServer:
    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args: Any) -> None:
            pass

        def _read_body(self) -> bytes:
            length = int(self.headers.get("Content-Length") or "0")
            return self.rfile.read(length) if length > 0 else b""

        def do_GET(self) -> None:  # noqa: N802
            state.requests.append(("GET", self.path, {k: v for k, v in self.headers.items()}, b""))
            if self.path == "/redirect-to-other":
                self.send_response(302)
                self.send_header("Location", "https://evil.example.com/steal")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            payload = f"ok secret={state.secret}".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self) -> None:  # noqa: N802
            body = self._read_body()
            headers = {k: v for k, v in self.headers.items()}
            state.requests.append(("POST", self.path, headers, body))
            if self.path.endswith("/v1/messages"):
                resp = json.dumps(
                    {
                        "id": "msg_1",
                        "usage": {"input_tokens": 12, "output_tokens": 8},
                    }
                ).encode("utf-8")
                ct = "application/json"
            elif self.path.endswith("/stream"):
                resp = (
                    b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
                    b'data: {"choices":[],"usage":{"prompt_tokens":7,"completion_tokens":3,"total_tokens":10}}\n\n'
                    b"data: [DONE]\n\n"
                )
                ct = "text/event-stream"
            else:
                resp = json.dumps(
                    {
                        "id": "chatcmpl-1",
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                    }
                ).encode("utf-8")
                ct = "application/json"
            self.send_response(200)
            self.send_header("Content-Type", ct)
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def _http_call(
    url: str,
    *,
    method: str = "POST",
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def test_usage_extraction_openai_and_anthropic_json_and_sse() -> None:
    openai_usage, ok1 = extract_usage_from_json(
        {"usage": {"prompt_tokens": 20, "completion_tokens": 4, "total_tokens": 24}}
    )
    assert ok1 is True and openai_usage == {"input_tokens": 20, "output_tokens": 4, "total_tokens": 24}

    anthropic_usage, ok2 = extract_usage_from_json({"usage": {"input_tokens": 11, "output_tokens": 9}})
    assert ok2 is True and anthropic_usage == {"input_tokens": 11, "output_tokens": 9, "total_tokens": 20}

    sse_payload = (
        b"event: message_start\n"
        b'data: {"type":"message_start","message":{"usage":{"input_tokens":15}}}\n\n'
        b"event: message_delta\n"
        b'data: {"type":"message_delta","usage":{"output_tokens":6}}\n\n'
    )
    sse_usage, ok3 = extract_usage_from_sse(sse_payload)
    assert ok3 is True and sse_usage == {"input_tokens": 15, "output_tokens": 6, "total_tokens": 21}


def test_vault_multitenant_lease_isolation_key_swap_and_budgets() -> None:
    state = _MockUpstreamState()
    upstream = _start_mock_upstream(state)
    upstream_url = f"http://127.0.0.1:{upstream.server_address[1]}/v1"

    try:
        with EgressVaultServer() as vault:
            lease_a = vault.issue_lease(
                run_id="run-1",
                execution_id="exec-a",
                max_calls=2,
                role_budgets={"search": 1},
                allow_loopback_upstream=True,
                wire_api="chat",
                upstream_base_url=upstream_url,
                upstream_api_key=state.secret,
            )
            lease_b = vault.issue_lease(
                run_id="run-1",
                execution_id="exec-b",
                max_calls=3,
                allow_loopback_upstream=True,
                wire_api="messages",
                upstream_base_url=upstream_url,
                upstream_api_key=state.secret,
            )

            # Lease A sends fake token -> vault swaps for real key and bills only Lease A.
            code, _ = _http_call(
                f"{vault.endpoint}/v1/chat/completions",
                headers={"Authorization": f"Bearer {lease_a.lease_token}", "X-Corsi-Model-Role": "search"},
                data=b'{"model":"m","messages":[]}',
            )
            assert code == 200
            assert state.requests[-1][2].get("Authorization") == f"Bearer {state.secret}"

            # Lease A second call on same role hits per-role budget (429).
            code_role, _ = _http_call(
                f"{vault.endpoint}/v1/chat/completions",
                headers={"Authorization": f"Bearer {lease_a.lease_token}", "X-Corsi-Model-Role": "search"},
                data=b'{"model":"m","messages":[]}',
            )
            assert code_role == 429

            # Lease A different role succeeds (call 2), third exceeds max_calls (429).
            code2, _ = _http_call(
                f"{vault.endpoint}/v1/chat/completions",
                headers={"Authorization": f"Bearer {lease_a.lease_token}"},
                data=b'{"model":"m","messages":[]}',
            )
            assert code2 == 200
            code3, _ = _http_call(
                f"{vault.endpoint}/v1/chat/completions",
                headers={"Authorization": f"Bearer {lease_a.lease_token}"},
                data=b'{"model":"m","messages":[]}',
            )
            assert code3 == 429

            # Lease B sends Anthropic /v1/messages request independently.
            code_b, _ = _http_call(
                f"{vault.endpoint}/v1/messages",
                headers={"x-api-key": lease_b.lease_token},
                data=b'{"model":"claude","messages":[]}',
            )
            assert code_b == 200
            assert state.requests[-1][2].get("x-api-key") == state.secret

            receipt_a = vault.revoke_lease(lease_a.lease_token)
            receipt_b = vault.revoke_lease(lease_b.lease_token)
            assert receipt_a.physical_calls == 2
            assert receipt_a.usage_tokens == {"input_tokens": 20, "output_tokens": 10, "total_tokens": 30}
            assert receipt_a.budget_rejections == {"search": 1, "shared": 1}

            assert receipt_b.physical_calls == 1
            assert receipt_b.usage_tokens == {"input_tokens": 12, "output_tokens": 8, "total_tokens": 20}

            # Revoked lease fails closed.
            code_revoked, _ = _http_call(
                f"{vault.endpoint}/v1/messages",
                headers={"x-api-key": lease_b.lease_token},
                data=b"{}",
            )
            assert code_revoked == 403
    finally:
        upstream.shutdown()
        upstream.server_close()


def test_vault_security_guard_blocks_imds_loopback_and_secret_leak() -> None:
    state = _MockUpstreamState()
    upstream = _start_mock_upstream(state)
    port = upstream.server_address[1]

    try:
        with EgressVaultServer() as vault:
            # Default allow_loopback_upstream=False rejects loopback HTTP target & IMDS.
            strict_lease = vault.issue_lease(
                run_id="run-sec",
                execution_id="exec-strict",
                allowed_domains=["127.0.0.1", "api.openai.com"],
                allow_loopback_upstream=False,
                wire_api="chat",
                upstream_base_url=f"http://127.0.0.1:{port}/v1",
                upstream_api_key="sk-secret",
            )
            code_loopback, _ = _http_call(
                f"{vault.endpoint}/v1/chat/completions",
                headers={"Authorization": f"Bearer {strict_lease.lease_token}"},
                data=b"{}",
            )
            assert code_loopback == 403

            code_imds, _ = _http_call(
                f"{vault.endpoint}/http://169.254.169.254/latest/meta-data/",
                method="GET",
                headers={"Authorization": f"Bearer {strict_lease.lease_token}"},
            )
            # Proxy mode checks URL path starting with http(s):// directly if routed or blocks non-LLM path.
            assert code_imds == 403

            # Explicit allow_loopback_upstream=True tests proxy anti-CVE 4-tuple check & response redaction.
            binding = SecretBinding(
                secret_id="svc-key",
                lower_fqdn="127.0.0.1",
                scheme_port=("http", port),
                inject_target="header",
                secret_value=state.secret,
            )
            dev_lease = vault.issue_lease(
                run_id="run-sec",
                execution_id="exec-dev",
                allowed_domains=["127.0.0.1"],
                secret_bindings=[binding],
                allow_loopback_upstream=True,
                wire_api="http",
            )
            # Wrong secret_id / host mismatch is rejected without calling upstream.
            code_mismatch, body_mismatch = _http_call(
                f"{vault.endpoint}/http://127.0.0.1:{port}/data",
                method="GET",
                headers={
                    "Authorization": f"Bearer {dev_lease.lease_token}",
                    "X-Corsi-Secret-Id": "wrong-id",
                },
            )
            # Note: urlopen uses path as /http://... so extract status via raw HTTPConnection when testing proxy path.
            assert code_mismatch in (403, 404)
            _ = body_mismatch

        import http.client

        with EgressVaultServer() as vault:
            binding = SecretBinding(
                secret_id="svc-key",
                lower_fqdn="127.0.0.1",
                scheme_port=("http", port),
                inject_target="header",
                secret_value=state.secret,
            )
            dev_lease = vault.issue_lease(
                run_id="run-sec",
                execution_id="exec-proxy",
                allowed_domains=["127.0.0.1"],
                secret_bindings=[binding],
                allow_loopback_upstream=True,
                wire_api="http",
            )
            conn = http.client.HTTPConnection("127.0.0.1", vault.port, timeout=5.0)
            try:
                conn.request(
                    "GET",
                    "http://169.254.169.254/latest/meta-data/",
                    headers={"Authorization": f"Bearer {dev_lease.lease_token}"},
                )
                r_imds = conn.getresponse()
                r_imds.read()
                assert r_imds.status == 403

                conn.request(
                    "GET",
                    f"http://127.0.0.1:{port}/secret-echo",
                    headers={
                        "Authorization": f"Bearer {dev_lease.lease_token}",
                        "X-Corsi-Secret-Id": "svc-key",
                    },
                )
                r_ok = conn.getresponse()
                ok_body = r_ok.read().decode("utf-8")
                assert r_ok.status == 200
                assert state.secret not in ok_body
                assert "[REDACTED]" in ok_body

                conn.request(
                    "GET",
                    f"http://127.0.0.1:{port}/secret-echo",
                    headers={
                        "Authorization": f"Bearer {dev_lease.lease_token}",
                        "X-Corsi-Secret-Id": "unknown-secret-id",
                    },
                )
                r_leak = conn.getresponse()
                r_leak.read()
                assert r_leak.status == 403
            finally:
                conn.close()
    finally:
        upstream.shutdown()
        upstream.server_close()


def test_vault_connect_tunnel_query_injection_and_observation_audit() -> None:
    import http.client
    import socket

    from corsi.substrate.telemetry.observation_stream import ObservationStream

    state = _MockUpstreamState()
    upstream = _start_mock_upstream(state)
    port = upstream.server_address[1]
    audit_events: list[dict[str, Any]] = []

    class _RecorderStream(ObservationStream):
        def __init__(self) -> None:
            pass

        def add(self, event: dict[str, Any]) -> None:
            audit_events.append(event)

        def flush(self) -> None:
            pass

    try:
        with EgressVaultServer(host="0.0.0.0", event_log=_RecorderStream()) as vault:
            assert vault.endpoint.startswith("http://127.0.0.1:")
            assert vault.container_endpoint.startswith("http://host.docker.internal:")

            q_binding = SecretBinding(
                secret_id="q-key",
                lower_fqdn="127.0.0.1",
                scheme_port=("http", port),
                inject_target="query",
                secret_value=state.secret,
                query_param="api_key",
            )
            lease = vault.issue_lease(
                run_id="run-conn",
                execution_id="exec-conn",
                allowed_domains=["127.0.0.1"],
                secret_bindings=[q_binding],
                allow_loopback_upstream=True,
                wire_api="http",
            )

            # Query parameter injection + response redaction + ObservationStream audit
            conn = http.client.HTTPConnection("127.0.0.1", vault.port, timeout=5.0)
            try:
                conn.request(
                    "GET",
                    f"http://127.0.0.1:{port}/hello",
                    headers={
                        "Authorization": f"Bearer {lease.lease_token}",
                        "X-Corsi-Secret-Id": "q-key",
                        "X-Corsi-Inject-Target": "query",
                    },
                )
                resp = conn.getresponse()
                resp.read()
                assert resp.status == 200
                assert f"api_key={state.secret}" in state.requests[-1][1]
            finally:
                conn.close()

            assert any(e.get("kind") == "egress_request" for e in audit_events)

            # HTTP CONNECT tunnel succeeds for allowlisted host and blocks unlisted host.
            raw_sock = socket.create_connection(("127.0.0.1", vault.port), timeout=5.0)
            try:
                raw_sock.sendall(
                    (
                        f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{port}\r\n"
                        f"Proxy-Authorization: Bearer {lease.lease_token}\r\n\r\n"
                    ).encode("ascii")
                )
                head = raw_sock.recv(1024)
                assert b"200 Connection Established" in head
                raw_sock.sendall(b"GET /hello HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
                tunneled = b""
                while True:
                    chunk = raw_sock.recv(4096)
                    if not chunk:
                        break
                    tunneled += chunk
                assert b"HTTP/1.1 200" in tunneled
            finally:
                raw_sock.close()

            blocked_sock = socket.create_connection(("127.0.0.1", vault.port), timeout=5.0)
            try:
                blocked_sock.sendall(
                    (
                        "CONNECT 169.254.169.254:80 HTTP/1.1\r\n"
                        "Host: 169.254.169.254:80\r\n"
                        f"Proxy-Authorization: Bearer {lease.lease_token}\r\n\r\n"
                    ).encode("ascii")
                )
                resp_head = blocked_sock.recv(1024)
                assert b"403" in resp_head
            finally:
                blocked_sock.close()

            # Forward-proxy request must fail closed when allowed_domains is empty.
            empty_allow_lease = vault.issue_lease(
                run_id="run-empty-allow",
                execution_id="exec-empty-allow",
                allowed_domains=(),
                allow_loopback_upstream=True,
                wire_api="chat",
                upstream_base_url=f"http://127.0.0.1:{port}/v1",
                upstream_api_key="sk-secret",
            )
            conn_empty = http.client.HTTPConnection("127.0.0.1", vault.port, timeout=5.0)
            try:
                conn_empty.request(
                    "GET",
                    f"http://127.0.0.1:{port}/hello",
                    headers={"Authorization": f"Bearer {empty_allow_lease.lease_token}"},
                )
                r_empty = conn_empty.getresponse()
                r_empty.read()
                assert r_empty.status == 403
            finally:
                conn_empty.close()
            assert any(
                rec.get("execution_id") == "exec-empty-allow" and rec.get("blocked_reason") == "domain_not_allowed"
                for rec in vault.audit_records
            )
    finally:
        upstream.shutdown()
        upstream.server_close()


def test_vault_injects_upstream_model_when_missing_and_honors_timeout() -> None:
    state = _MockUpstreamState()
    upstream = _start_mock_upstream(state)
    port = upstream.server_address[1]
    try:
        with EgressVaultServer(host="127.0.0.1", port=0, upstream_timeout=45.0) as vault:
            assert vault._upstream_timeout == 45.0
            lease = vault.issue_lease(
                run_id="run-model-fallback",
                execution_id="exec-model-fallback",
                allow_loopback_upstream=True,
                wire_api="chat",
                upstream_base_url=f"http://127.0.0.1:{port}/v1",
                upstream_api_key="sk-secret",
                upstream_model="DeepSeek-V4.1-Flash-1017",
            )
            headers = {
                "Authorization": f"Bearer {lease.lease_token}",
                "Content-Type": "application/json",
            }

            st1, _ = _http_call(
                f"{vault.endpoint}/v1/chat/completions",
                headers=headers,
                data=json.dumps({"model": "", "messages": [{"role": "user", "content": "hi"}]}).encode(),
            )
            assert st1 == 200
            sent1 = json.loads(state.requests[-1][3].decode())
            assert sent1["model"] == "DeepSeek-V4.1-Flash-1017"

            st2, _ = _http_call(
                f"{vault.endpoint}/v1/chat/completions",
                headers=headers,
                data=json.dumps({"model": "custom-explicit", "messages": [{"role": "user", "content": "hi"}]}).encode(),
            )
            assert st2 == 200
            sent2 = json.loads(state.requests[-1][3].decode())
            assert sent2["model"] == "custom-explicit"
    finally:
        upstream.shutdown()
        upstream.server_close()
