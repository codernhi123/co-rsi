# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Anti-CVE HTTP/HTTPS egress proxy with strict credential binding and IMDS blocking."""

from __future__ import annotations

import json
import threading
import time
import urllib.parse
from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from corsi.substrate.sandbox.egress.guard import (
    ErrEgressBlocked,
    ErrSecretLeak,
    SecretBinding,
    extract_raw_host_port,
    is_blocked_egress_host,
    normalize_fqdn,
    redact_secrets,
    render_nftables_egress_rules,
    strip_cross_origin_headers,
    verify_egress_destination,
)
from corsi.substrate.sandbox.egress.transport import (
    HOP_BY_HOP_HEADERS,
    REDIRECT_STATUSES,
    append_query_param,
    resolve_and_verify_ip,
    send_upstream_once,
    strip_query_param,
)

__all__ = [
    "EgressProxyServer",
    "ErrEgressBlocked",
    "ErrSecretLeak",
    "SecretBinding",
    "is_blocked_egress_host",
    "normalize_fqdn",
    "redact_secrets",
    "render_nftables_egress_rules",
    "strip_cross_origin_headers",
    "verify_egress_destination",
]

_REDIRECT_STATUSES = REDIRECT_STATUSES
_HOP_BY_HOP_HEADERS = HOP_BY_HOP_HEADERS
_strip_query_param = strip_query_param
_append_query_param = append_query_param
_resolve_and_verify_ip = resolve_and_verify_ip


class EgressProxyServer:
    """Local HTTP egress gateway enforcing IMDS blocking, 4-tuple secret binding, and redirect stripping."""

    def __init__(
        self,
        bindings: Sequence[SecretBinding] = (),
        allowed_domains: Sequence[str] = (),
        allow_loopback_upstream: bool = False,
        max_redirects: int = 5,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        event_log: Any = None,
    ) -> None:
        self._bindings: tuple[SecretBinding, ...] = tuple(bindings)
        self._binding_map: dict[tuple[str, str, tuple[str, int], str], SecretBinding] = {
            b.key(): b for b in self._bindings
        }
        self._allowed_domains: frozenset[str] = frozenset(normalize_fqdn(d) for d in allowed_domains)
        self._allow_loopback_upstream = allow_loopback_upstream
        self._max_redirects = max_redirects
        self._bind_host = host
        self._bind_port = port
        self._event_log = event_log
        self._lock = threading.Lock()
        self.audit_records: list[dict[str, object]] = []
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        if self._server is None:
            return self._bind_port
        return int(self._server.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://{self._bind_host}:{self.port}"

    def start(self) -> int:
        if self._server is not None:
            return self.port
        proxy = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            @staticmethod
            def log_message(*_args: object) -> None:
                return

        def _dispatch(handler_self: BaseHTTPRequestHandler) -> None:
            proxy.handle_request(handler_self, handler_self.command)

        for method_name in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
            setattr(_Handler, f"do_{method_name}", _dispatch)

        server = ThreadingHTTPServer((self._bind_host, self._bind_port), _Handler)
        server.daemon_threads = True
        self._server = server
        self._thread = threading.Thread(target=server.serve_forever, daemon=True)
        self._thread.start()
        return self.port

    def stop(self) -> None:
        server = self._server
        thread = self._thread
        self._server = None
        self._thread = None
        if server is not None:
            server.shutdown()
            server.server_close()
        if thread is not None:
            thread.join(timeout=5.0)

    def __enter__(self) -> EgressProxyServer:
        self.start()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.stop()

    def _record_audit(self, entry: dict[str, object]) -> None:
        with self._lock:
            self.audit_records.append(entry)
            if self._event_log is not None:
                kind = "egress_blocked" if entry.get("blocked_reason") is not None else "egress_request"
                command_id = entry.get("command_id")
                cmd_id_str = str(command_id) if command_id is not None else None
                ts_val = entry.get("ts")
                ts_float = float(ts_val) if isinstance(ts_val, (int, float)) else None
                payload_entry = dict(entry)
                if self._bindings and isinstance(payload_entry.get("final_url"), str):
                    secrets = tuple(b.secret_value for b in self._bindings)
                    payload_entry["final_url"] = redact_secrets(payload_entry["final_url"], secrets)
                self._event_log.add(
                    {
                        "run_id": getattr(self._event_log, "run_id", None),
                        "kind": kind,
                        "command_id": cmd_id_str,
                        "ts": ts_float if ts_float is not None else time.time(),
                        "payload": payload_entry,
                    }
                )
                self._event_log.flush()

    @staticmethod
    def _send_json_error(
        handler: BaseHTTPRequestHandler,
        status: int,
        payload: dict[str, object],
    ) -> None:
        body = json.dumps(payload).encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(body)

    def _check_destination(self, raw_host: str, norm_host: str) -> str | None:
        if is_blocked_egress_host(raw_host, allow_loopback=self._allow_loopback_upstream):
            return "imds_or_private_network"
        if self._allowed_domains and norm_host not in self._allowed_domains:
            return "domain_not_allowed"
        return None

    @staticmethod
    def _build_initial_headers(
        handler: BaseHTTPRequestHandler,
    ) -> list[tuple[str, str]]:
        headers: list[tuple[str, str]] = []
        for key, value in handler.headers.items():
            lower_key = key.lower()
            if lower_key in _HOP_BY_HOP_HEADERS or lower_key == "host" or lower_key.startswith("x-corsi-"):
                continue
            headers.append((key, value))
        return headers

    _send_upstream_once = staticmethod(send_upstream_once)

    def handle_request(self, handler: BaseHTTPRequestHandler, method: str) -> None:
        content_len = int(handler.headers.get("Content-Length") or "0")
        req_body = handler.rfile.read(content_len) if content_len > 0 else b""

        target_url = handler.headers.get("X-Corsi-Target-Url")
        if not target_url and handler.path.startswith(("http://", "https://")):
            target_url = handler.path

        secret_id = handler.headers.get("X-Corsi-Secret-Id")
        inject_target = handler.headers.get("X-Corsi-Inject-Target", "header")
        command_id = handler.headers.get("X-Corsi-Command-Id")

        audit_base: dict[str, object] = {
            "ts": time.time(),
            "command_id": command_id,
            "method": method,
            "target_url": target_url,
            "secret_id": secret_id,
            "inject_target": inject_target if secret_id else None,
            "stripped_credentials": False,
            "blocked_reason": None,
            "error": None,
            "redirects": 0,
            "status": None,
        }

        if not target_url:
            audit_base["status"] = 400
            audit_base["error"] = "missing_target_url"
            self._record_audit(audit_base)
            self._send_json_error(handler, 400, {"error": "missing_target_url"})
            return

        try:
            scheme, norm_host, port = verify_egress_destination(
                target_url, allow_loopback=self._allow_loopback_upstream
            )
        except ValueError as exc:
            audit_base["status"] = 400
            audit_base["error"] = str(exc)
            self._record_audit(audit_base)
            self._send_json_error(handler, 400, {"error": str(exc)})
            return
        except ErrEgressBlocked:
            audit_base["status"] = 403
            audit_base["blocked_reason"] = "imds_or_private_network"
            audit_base["error"] = "ErrEgressBlocked"
            self._record_audit(audit_base)
            self._send_json_error(
                handler,
                403,
                {"error": "ErrEgressBlocked", "blocked_reason": "imds_or_private_network"},
            )
            return

        active_binding: SecretBinding | None = None
        if secret_id is not None:
            lookup_key = (secret_id, norm_host, (scheme, port), inject_target)
            active_binding = self._binding_map.get(lookup_key)
            if active_binding is None:
                audit_base["status"] = 403
                audit_base["blocked_reason"] = "secret_binding_mismatch"
                audit_base["error"] = "ErrSecretLeak"
                self._record_audit(audit_base)
                self._send_json_error(handler, 403, {"error": "ErrSecretLeak"})
                return

        if self._allowed_domains and norm_host not in self._allowed_domains:
            audit_base["status"] = 403
            audit_base["blocked_reason"] = "domain_not_allowed"
            audit_base["error"] = "ErrEgressBlocked"
            self._record_audit(audit_base)
            self._send_json_error(
                handler,
                403,
                {"error": "ErrEgressBlocked", "blocked_reason": "domain_not_allowed"},
            )
            return

        headers = self._build_initial_headers(handler)
        current_url = target_url
        injected_header_lower: str | None = None
        injected_query_param: str | None = None
        if active_binding is not None:
            if active_binding.inject_target == "header":
                injected_header_lower = active_binding.header_name.lower()
                headers = [(k, v) for k, v in headers if k.lower() != injected_header_lower]
                headers.append(
                    (active_binding.header_name, f"{active_binding.value_prefix}{active_binding.secret_value}")
                )
            else:
                injected_query_param = active_binding.query_param
                current_url = _append_query_param(current_url, active_binding.query_param, active_binding.secret_value)

        origin_0 = (scheme, norm_host, port)
        current_method = method
        current_body = req_body
        stripped_credentials = False

        for hop in range(self._max_redirects + 1):
            try:
                cur_scheme, cur_raw_host, cur_norm_host, cur_port = extract_raw_host_port(current_url)
            except ValueError as exc:
                audit_base["status"] = 400
                audit_base["error"] = str(exc)
                self._record_audit(audit_base)
                self._send_json_error(handler, 400, {"error": str(exc)})
                return

            blocked_reason = self._check_destination(cur_raw_host, cur_norm_host)
            if blocked_reason is not None:
                audit_base["status"] = 403
                audit_base["blocked_reason"] = blocked_reason
                audit_base["error"] = "ErrEgressBlocked"
                audit_base["redirects"] = hop
                audit_base["stripped_credentials"] = stripped_credentials
                self._record_audit(audit_base)
                self._send_json_error(handler, 403, {"error": "ErrEgressBlocked", "blocked_reason": blocked_reason})
                return

            try:
                connect_addr = _resolve_and_verify_ip(
                    cur_norm_host, cur_port, allow_loopback=self._allow_loopback_upstream
                )
            except ErrEgressBlocked:
                audit_base["status"] = 403
                audit_base["blocked_reason"] = "imds_or_private_network"
                audit_base["error"] = "ErrEgressBlocked"
                audit_base["redirects"] = hop
                audit_base["stripped_credentials"] = stripped_credentials
                self._record_audit(audit_base)
                self._send_json_error(
                    handler,
                    403,
                    {"error": "ErrEgressBlocked", "blocked_reason": "imds_or_private_network"},
                )
                return
            except OSError as exc:
                audit_base["status"] = 502
                audit_base["error"] = f"upstream_connect_error:{exc}"
                audit_base["redirects"] = hop
                self._record_audit(audit_base)
                self._send_json_error(handler, 502, {"error": str(exc)})
                return

            try:
                status, resp_headers, resp_body = self._send_upstream_once(
                    method=current_method,
                    target_url=current_url,
                    connect_addr=connect_addr,
                    scheme=cur_scheme,
                    norm_host=cur_norm_host,
                    port=cur_port,
                    headers=headers,
                    body=current_body,
                )
            except Exception as exc:
                audit_base["status"] = 502
                audit_base["error"] = f"upstream_error:{exc}"
                audit_base["redirects"] = hop
                self._record_audit(audit_base)
                self._send_json_error(handler, 502, {"error": str(exc)})
                return

            location = next((v for k, v in resp_headers if k.lower() == "location"), None)
            if status in _REDIRECT_STATUSES and location is not None:
                if hop >= self._max_redirects:
                    audit_base["status"] = 502
                    audit_base["error"] = "max_redirects_exceeded"
                    audit_base["redirects"] = hop
                    audit_base["stripped_credentials"] = stripped_credentials
                    self._record_audit(audit_base)
                    self._send_json_error(handler, 502, {"error": "max_redirects_exceeded"})
                    return

                next_url = urllib.parse.urljoin(current_url, location)
                try:
                    next_scheme, _, next_norm_host, next_port = extract_raw_host_port(next_url)
                except ValueError as exc:
                    audit_base["status"] = 502
                    audit_base["error"] = f"invalid_redirect_url:{exc}"
                    self._record_audit(audit_base)
                    self._send_json_error(handler, 502, {"error": str(exc)})
                    return

                next_origin = (next_scheme, next_norm_host, next_port)
                if next_origin != origin_0:
                    extra = (injected_header_lower,) if injected_header_lower is not None else ()
                    headers = strip_cross_origin_headers(headers, origin_0, next_origin, extra_headers=extra)
                    if injected_query_param is not None:
                        next_url = _strip_query_param(next_url, injected_query_param)
                    stripped_credentials = True

                if status == 303 or (status in (301, 302) and current_method not in ("GET", "HEAD")):
                    current_method = "GET"
                    current_body = b""
                    headers = [(k, v) for k, v in headers if k.lower() not in ("content-length", "content-type")]

                current_url = next_url
                continue

            secrets = tuple(b.secret_value for b in self._bindings)
            redacted_body = redact_secrets(resp_body, secrets)
            if not isinstance(redacted_body, bytes):
                raise TypeError("redact_secrets must return bytes for bytes payload")

            audit_base["status"] = status
            audit_base["redirects"] = hop
            audit_base["stripped_credentials"] = stripped_credentials
            audit_base["final_url"] = current_url
            self._record_audit(audit_base)

            handler.send_response(status)
            for key, value in resp_headers:
                lower_key = key.lower()
                if lower_key in _HOP_BY_HOP_HEADERS or lower_key == "content-length":
                    continue
                redacted_val = redact_secrets(value, secrets)
                if not isinstance(redacted_val, str):
                    raise TypeError("redact_secrets must return str for str header")
                handler.send_header(key, redacted_val)
            handler.send_header("Content-Length", str(len(redacted_body)))
            handler.send_header("Connection", "close")
            handler.end_headers()
            if method != "HEAD":
                handler.wfile.write(redacted_body)
            return
