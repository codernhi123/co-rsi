# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared multi-tenant egress vault enforcing per-lease credentials, budgets, and anti-CVE checks."""

from __future__ import annotations

import json
import secrets
import threading
import time
import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Literal

from corsi.substrate.sandbox.errors import SandboxUnavailableError

from .guard import (
    ErrEgressBlocked,
    SecretBinding,
    extract_raw_host_port,
    is_blocked_egress_host,
    normalize_fqdn,
    redact_secrets,
    strip_cross_origin_headers,
    verify_egress_destination,
)
from .metering import EgressLease, MeteringReceipt, extract_usage_from_json, extract_usage_from_sse
from .transport import (
    HOP_BY_HOP_HEADERS,
    REDIRECT_STATUSES,
    append_query_param,
    relay_connect_tunnel,
    resolve_and_verify_ip,
    send_upstream_once,
    strip_query_param,
)

_LLM_PREFIXES = (
    "/v1/chat/completions",
    "/v1/responses",
    "/v1/messages",
    "/chat/completions",
    "/responses",
    "/messages",
)


@dataclass
class _LeaseState:
    lease: EgressLease
    revoked: bool = False
    physical_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    role_calls: dict[str, int] = field(default_factory=dict)
    budget_rejections: dict[str, int] = field(default_factory=dict)
    security_violations: list[str] = field(default_factory=list)
    unknown_usage: bool = False
    binding_map: dict[tuple[str, str, tuple[str, int], str], SecretBinding] = field(default_factory=dict)
    allowed_domains: frozenset[str] = frozenset()

    def to_receipt(self) -> MeteringReceipt:
        usage: dict[str, int] = {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
        }
        return MeteringReceipt(
            run_id=self.lease.run_id,
            execution_id=self.lease.execution_id,
            physical_calls=self.physical_calls,
            usage_tokens=usage,
            budget_rejections=dict(self.budget_rejections),
            security_violations=tuple(self.security_violations),
            audit_complete=not self.unknown_usage,
            unknown_usage=self.unknown_usage,
        )


def _extract_lease_token(headers: Mapping[str, str]) -> str | None:
    auth = headers.get("Authorization") or headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    x_api_key = headers.get("x-api-key") or headers.get("X-Api-Key")
    if x_api_key:
        return x_api_key.strip()
    proxy_auth = headers.get("Proxy-Authorization") or headers.get("proxy-authorization") or ""
    if proxy_auth.lower().startswith("bearer "):
        return proxy_auth[7:].strip()
    return None


def _is_llm_path(path: str) -> bool:
    clean = path.split("?", 1)[0]
    return any(clean == prefix or clean.endswith(prefix) for prefix in _LLM_PREFIXES)


def _filter_outbound_headers(headers: Mapping[str, str], *, extra_drop: frozenset[str]) -> list[tuple[str, str]]:
    result: list[tuple[str, str]] = []
    for key, value in headers.items():
        lower = key.lower()
        if lower in HOP_BY_HOP_HEADERS or lower in extra_drop or lower.startswith("x-corsi-"):
            continue
        result.append((key, value))
    return result


def _build_upstream_url(base_url: str, req_path: str) -> str:
    parsed_base = urllib.parse.urlsplit(base_url.rstrip("/"))
    clean_req = req_path if req_path.startswith("/") else "/" + req_path
    base_path = parsed_base.path.rstrip("/")
    if base_path.endswith("/v1") and clean_req.startswith("/v1/"):
        joined_path = base_path + clean_req[3:]
    else:
        joined_path = base_path + clean_req
    return urllib.parse.urlunsplit((parsed_base.scheme, parsed_base.netloc, joined_path, "", ""))


def _parse_connect_authority(authority: str) -> tuple[str, int]:
    if not authority or "/" in authority or "@" in authority:
        raise ValueError(f"Invalid CONNECT authority: {authority!r}")
    parsed = urllib.parse.urlsplit(f"https://{authority}")
    if not parsed.hostname or parsed.port is None:
        raise ValueError(f"CONNECT authority must include host and port: {authority!r}")
    return normalize_fqdn(parsed.hostname), int(parsed.port)


def _normalize_advertised_endpoint(endpoint: str | None) -> str | None:
    if endpoint is None:
        return None
    cleaned = endpoint.strip().rstrip("/")
    if not cleaned:
        raise ValueError("vault_advertised_endpoint must be a non-empty http(s) URL")
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"vault_advertised_endpoint must be a valid http(s) URL, got {endpoint!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("vault_advertised_endpoint must not embed credentials")
    return cleaned


class EgressVaultServer:
    """Shared host-side multi-tenant egress gateway with lease isolation and metering."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        advertised_container_host: str = "host.docker.internal",
        advertised_endpoint: str | None = None,
        upstream_timeout: float = 120.0,
        event_log: Any = None,
    ) -> None:
        self._bind_host = host
        self._bind_port = port
        self._advertised_container_host = advertised_container_host
        self._advertised_endpoint = _normalize_advertised_endpoint(advertised_endpoint)
        self._upstream_timeout = float(upstream_timeout)
        self._event_log = event_log
        self._lock = threading.RLock()
        self._leases: dict[str, _LeaseState] = {}
        self.audit_records: list[dict[str, object]] = []
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> int:
        if self._server is not None:
            return self.port
        vault = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args: Any) -> None:
                pass

            def dispatch(self) -> None:
                length = int(self.headers.get("Content-Length") or "0")
                req_body = self.rfile.read(length) if length > 0 else b""
                req_headers = {key: val for key, val in self.headers.items()}
                status, resp_headers, resp_body = vault.handle_request(
                    self.command,
                    self.path,
                    req_headers,
                    req_body,
                )
                self.send_response(status)
                for key, val in resp_headers:
                    if key.lower() not in HOP_BY_HOP_HEADERS and key.lower() != "content-length":
                        self.send_header(key, val)
                self.send_header("Content-Length", str(len(resp_body)))
                self.send_header("Connection", "close")
                self.end_headers()
                if self.command != "HEAD" and resp_body:
                    self.wfile.write(resp_body)

        def _dispatch_connect(handler_self: BaseHTTPRequestHandler) -> None:
            vault.handle_connect(handler_self)

        def _dispatch_method(handler_self: BaseHTTPRequestHandler) -> None:
            handler_self.dispatch()

        _Handler.do_CONNECT = _dispatch_connect
        for method_name in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
            setattr(_Handler, f"do_{method_name}", _dispatch_method)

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

    def __enter__(self) -> EgressVaultServer:
        self.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.stop()

    @property
    def port(self) -> int:
        if self._server is None:
            raise RuntimeError("EgressVaultServer is not running")
        return int(self._server.server_address[1])

    @property
    def endpoint(self) -> str:
        host = "127.0.0.1" if self._bind_host in ("0.0.0.0", "::", "") else self._bind_host
        return f"http://{host}:{self.port}"

    @property
    def container_endpoint(self) -> str:
        return f"http://{self._advertised_container_host}:{self.port}"

    def endpoint_for_reachability(self, reachability: str) -> str:
        """Resolve the workload-facing Vault endpoint for a backend reachability model."""
        if self._advertised_endpoint is not None:
            return self._advertised_endpoint
        if reachability == "container_bridge":
            return self.container_endpoint
        if reachability == "loopback":
            return self.endpoint
        raise SandboxUnavailableError(
            f"Sandbox backend with vault_reachability={reachability!r} requires sandbox.vault_advertised_endpoint"
        )

    def _record_audit(self, entry: dict[str, object], secrets_to_redact: Sequence[str] = ()) -> None:
        payload_entry = dict(entry)
        if secrets_to_redact and isinstance(payload_entry.get("final_url"), str):
            payload_entry["final_url"] = redact_secrets(payload_entry["final_url"], secrets_to_redact)
        with self._lock:
            self.audit_records.append(payload_entry)
            if self._event_log is not None:
                kind = "egress_blocked" if payload_entry.get("blocked_reason") is not None else "egress_request"
                cmd_id = payload_entry.get("command_id")
                self._event_log.add(
                    {
                        "run_id": payload_entry.get("run_id") or getattr(self._event_log, "run_id", None),
                        "execution_id": payload_entry.get("execution_id"),
                        "kind": kind,
                        "command_id": str(cmd_id) if cmd_id is not None else None,
                        "ts": float(payload_entry.get("ts") or time.time()),
                        "payload": payload_entry,
                    }
                )
                self._event_log.flush()

    def issue_lease(
        self,
        *,
        run_id: str,
        execution_id: str,
        allowed_domains: Sequence[str] = (),
        secret_bindings: Sequence[SecretBinding] = (),
        max_calls: int = 11,
        role_budgets: Mapping[str, int] | None = None,
        allow_loopback_upstream: bool = False,
        wire_api: Literal["chat", "responses", "messages", "http"] = "chat",
        upstream_base_url: str | None = None,
        upstream_api_key: str | None = None,
        upstream_model: str | None = None,
        deadline_at: float | None = None,
    ) -> EgressLease:
        """Mint a unique per-execution egress lease."""
        if not run_id or not execution_id:
            raise ValueError("run_id and execution_id are required")
        if type(max_calls) is not int or max_calls < 0:
            raise ValueError(f"max_calls must be a non-negative int, got {max_calls!r}")
        token = f"corsi-lease-{secrets.token_hex(16)}"
        normalized_domains = tuple(normalize_fqdn(d) for d in allowed_domains)
        bindings = tuple(secret_bindings)
        lease = EgressLease(
            lease_token=token,
            run_id=run_id,
            execution_id=execution_id,
            allowed_domains=normalized_domains,
            secret_bindings=bindings,
            max_calls=max_calls,
            role_budgets=dict(role_budgets or {}),
            allow_loopback_upstream=allow_loopback_upstream,
            wire_api=wire_api,
            upstream_base_url=upstream_base_url,
            upstream_api_key=upstream_api_key,
            upstream_model=upstream_model,
            deadline_at=deadline_at,
        )
        state = _LeaseState(
            lease=lease,
            binding_map={b.key(): b for b in bindings},
            allowed_domains=frozenset(normalized_domains),
        )
        with self._lock:
            self._leases[token] = state
        return lease

    def revoke_lease(self, lease_token: str) -> MeteringReceipt:
        """Idempotently revoke a lease and return its final MeteringReceipt."""
        with self._lock:
            state = self._leases.get(lease_token)
            if state is None:
                raise KeyError(f"Unknown lease token: {lease_token!r}")
            state.revoked = True
            return state.to_receipt()

    def receipt(self, lease_token: str) -> MeteringReceipt:
        """Return a snapshot MeteringReceipt for an issued lease."""
        with self._lock:
            state = self._leases.get(lease_token)
            if state is None:
                raise KeyError(f"Unknown lease token: {lease_token!r}")
            return state.to_receipt()

    @staticmethod
    def _json_error(status: int, code: str, message: str) -> tuple[int, list[tuple[str, str]], bytes]:
        payload = json.dumps({"error": {"code": code, "message": message}}).encode("utf-8")
        return status, [("Content-Type", "application/json")], payload

    def _authorize_lease(self, headers: Mapping[str, str]) -> _LeaseState | None:
        token = _extract_lease_token(headers)
        if not token:
            return None
        with self._lock:
            state = self._leases.get(token)
            if state is None or state.revoked:
                return None
            if state.lease.deadline_at is not None and time.time() >= state.lease.deadline_at:
                return None
            return state

    @staticmethod
    def _send_handler_json_error(
        handler: BaseHTTPRequestHandler,
        status: int,
        code: str,
        message: str,
    ) -> None:
        body = json.dumps({"error": {"code": code, "message": message}}).encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.wfile.write(body)

    def handle_connect(self, handler: BaseHTTPRequestHandler) -> None:
        req_headers = {key: val for key, val in handler.headers.items()}
        state = self._authorize_lease(req_headers)
        if state is None:
            self._send_handler_json_error(handler, 403, "unauthorized_lease", "Missing, revoked, or expired lease")
            return

        audit_entry: dict[str, object] = {
            "ts": time.time(),
            "run_id": state.lease.run_id,
            "execution_id": state.lease.execution_id,
            "command_id": req_headers.get("X-Corsi-Command-Id"),
            "method": "CONNECT",
            "target_url": handler.path,
            "blocked_reason": None,
            "status": None,
        }
        try:
            norm_host, port = _parse_connect_authority(handler.path)
        except ValueError as exc:
            audit_entry["status"] = 400
            audit_entry["error"] = str(exc)
            self._record_audit(audit_entry)
            self._send_handler_json_error(handler, 400, "invalid_connect_authority", str(exc))
            return

        if is_blocked_egress_host(norm_host, allow_loopback=state.lease.allow_loopback_upstream):
            with self._lock:
                state.security_violations.append("imds_or_private_network")
            audit_entry["status"] = 403
            audit_entry["blocked_reason"] = "imds_or_private_network"
            self._record_audit(audit_entry)
            self._send_handler_json_error(handler, 403, "egress_blocked", "Destination blocked by egress guard")
            return

        if not state.allowed_domains or norm_host not in state.allowed_domains:
            with self._lock:
                state.security_violations.append(f"domain_not_allowlisted:{norm_host}")
            audit_entry["status"] = 403
            audit_entry["blocked_reason"] = "domain_not_allowed"
            self._record_audit(audit_entry)
            self._send_handler_json_error(handler, 403, "egress_blocked", f"Domain {norm_host!r} not allowlisted")
            return

        try:
            connect_addr = resolve_and_verify_ip(
                norm_host,
                port,
                allow_loopback=state.lease.allow_loopback_upstream,
            )
        except ErrEgressBlocked as exc:
            with self._lock:
                state.security_violations.append(str(exc))
            audit_entry["status"] = 403
            audit_entry["blocked_reason"] = "imds_or_private_network"
            self._record_audit(audit_entry)
            self._send_handler_json_error(handler, 403, "egress_blocked", str(exc))
            return
        except OSError as exc:
            audit_entry["status"] = 502
            audit_entry["error"] = str(exc)
            self._record_audit(audit_entry)
            self._send_handler_json_error(handler, 502, "upstream_error", str(exc))
            return

        audit_entry["status"] = 200
        self._record_audit(audit_entry)
        try:
            relay_connect_tunnel(handler, connect_addr, port)
        except OSError as exc:
            audit_entry["status"] = 502
            audit_entry["error"] = str(exc)
            self._record_audit(audit_entry)
            self._send_handler_json_error(handler, 502, "upstream_error", str(exc))

    def handle_request(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes,
    ) -> tuple[int, list[tuple[str, str]], bytes]:
        state = self._authorize_lease(headers)
        if state is None:
            return self._json_error(403, "unauthorized_lease", "Missing, revoked, or expired egress lease")

        if path.startswith("http://") or path.startswith("https://"):
            return self._handle_proxy_request(state, method, path, headers, body)
        if _is_llm_path(path) and state.lease.upstream_base_url:
            return self._handle_llm_request(state, method, path, headers, body)
        return self._json_error(403, "egress_blocked", "Request path not authorized for this lease")

    def _reserve_call_budget(self, state: _LeaseState, role_name: str | None) -> str | None:
        with self._lock:
            if state.lease.max_calls > 0 and state.physical_calls >= state.lease.max_calls:
                state.budget_rejections["shared"] = state.budget_rejections.get("shared", 0) + 1
                return "shared_budget_exhausted"
            if role_name is not None and role_name in state.lease.role_budgets:
                role_cap = state.lease.role_budgets.get(role_name, 0)
                used = state.role_calls.get(role_name, 0)
                if used >= role_cap:
                    state.budget_rejections[role_name] = state.budget_rejections.get(role_name, 0) + 1
                    return f"role_budget_exhausted:{role_name}"
                state.role_calls[role_name] = used + 1
            state.physical_calls += 1
            return None

    def _handle_llm_request(
        self,
        state: _LeaseState,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes,
    ) -> tuple[int, list[tuple[str, str]], bytes]:
        base_url = state.lease.upstream_base_url
        if not base_url:
            return self._json_error(403, "no_upstream", "Lease has no configured LLM upstream")

        role_name = headers.get("X-Corsi-Model-Role") or headers.get("x-corsi-model-role")
        rejection = self._reserve_call_budget(state, role_name)
        if rejection is not None:
            self._record_audit(
                {
                    "ts": time.time(),
                    "run_id": state.lease.run_id,
                    "execution_id": state.lease.execution_id,
                    "method": method,
                    "target_url": path,
                    "blocked_reason": rejection,
                    "status": 429,
                }
            )
            return self._json_error(429, rejection, "Model call budget exhausted")

        target_url = _build_upstream_url(base_url, path)
        outbound_headers = _filter_outbound_headers(
            headers,
            extra_drop=frozenset({"authorization", "x-api-key", "host", "content-length"}),
        )
        api_key = state.lease.upstream_api_key
        if api_key:
            if state.lease.wire_api == "messages" or path.rstrip("/").endswith("/messages"):
                outbound_headers.append(("x-api-key", api_key))
            else:
                outbound_headers.append(("Authorization", f"Bearer {api_key}"))

        if state.lease.upstream_model and body:
            try:
                parsed_body = json.loads(body.decode("utf-8"))
            except ValueError:
                parsed_body = None
            if isinstance(parsed_body, dict) and not parsed_body.get("model"):
                parsed_body["model"] = state.lease.upstream_model
                body = json.dumps(parsed_body).encode("utf-8")

        try:
            scheme, norm_host, port = verify_egress_destination(
                target_url,
                allow_loopback=state.lease.allow_loopback_upstream,
            )
            connect_addr = resolve_and_verify_ip(
                norm_host,
                port,
                allow_loopback=state.lease.allow_loopback_upstream,
            )
            status, resp_headers, resp_body = send_upstream_once(
                method=method,
                target_url=target_url,
                connect_addr=connect_addr,
                scheme=scheme,
                norm_host=norm_host,
                port=port,
                headers=outbound_headers,
                body=body,
                timeout=self._upstream_timeout,
            )
        except ErrEgressBlocked as exc:
            with self._lock:
                state.security_violations.append(str(exc))
                state.unknown_usage = True
            self._record_audit(
                {
                    "ts": time.time(),
                    "run_id": state.lease.run_id,
                    "execution_id": state.lease.execution_id,
                    "method": method,
                    "target_url": target_url,
                    "blocked_reason": "imds_or_private_network",
                    "status": 403,
                }
            )
            return self._json_error(403, "egress_blocked", "Upstream destination blocked by egress guard")
        except Exception as exc:
            with self._lock:
                state.unknown_usage = True
            self._record_audit(
                {
                    "ts": time.time(),
                    "run_id": state.lease.run_id,
                    "execution_id": state.lease.execution_id,
                    "method": method,
                    "target_url": target_url,
                    "error": str(exc),
                    "status": 502,
                }
            )
            return self._json_error(502, "upstream_error", f"Upstream request failed: {exc}")

        content_type = next((v.lower() for k, v in resp_headers if k.lower() == "content-type"), "")
        self._record_llm_usage(state, status, content_type, resp_body)
        self._record_audit(
            {
                "ts": time.time(),
                "run_id": state.lease.run_id,
                "execution_id": state.lease.execution_id,
                "method": method,
                "final_url": target_url,
                "blocked_reason": None,
                "status": status,
            },
            secrets_to_redact=[api_key] if api_key else (),
        )

        if api_key:
            redacted = redact_secrets(resp_body, [api_key])
            resp_body = redacted if isinstance(redacted, bytes) else redacted.encode("utf-8")
            resp_headers = [
                (k, str(redact_secrets(v, [api_key])))
                for k, v in resp_headers
                if k.lower() not in HOP_BY_HOP_HEADERS and k.lower() != "content-length"
            ]
        return status, resp_headers, resp_body

    def _record_llm_usage(self, state: _LeaseState, status: int, content_type: str, resp_body: bytes) -> None:
        if status >= 400:
            with self._lock:
                state.unknown_usage = True
            return
        if "text/event-stream" in content_type:
            usage, complete = extract_usage_from_sse(resp_body)
        else:
            try:
                parsed = json.loads(resp_body.decode("utf-8"))
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                usage, complete = extract_usage_from_json(parsed)
            else:
                usage, complete = {}, False
        with self._lock:
            if not complete:
                state.unknown_usage = True
            state.input_tokens += usage.get("input_tokens", 0)
            state.output_tokens += usage.get("output_tokens", 0)
            state.total_tokens += usage.get("total_tokens", 0)

    def _handle_proxy_request(
        self,
        state: _LeaseState,
        method: str,
        target_url: str,
        headers: dict[str, str],
        body: bytes,
    ) -> tuple[int, list[tuple[str, str]], bytes]:
        secret_id = headers.get("X-Corsi-Secret-Id") or headers.get("x-corsi-secret-id")
        inject_target = headers.get("X-Corsi-Inject-Target") or headers.get("x-corsi-inject-target") or "header"

        try:
            scheme, norm_host, port = verify_egress_destination(
                target_url,
                allow_loopback=state.lease.allow_loopback_upstream,
            )
        except (ErrEgressBlocked, ValueError) as exc:
            with self._lock:
                state.security_violations.append(str(exc))
            self._record_audit(
                {
                    "ts": time.time(),
                    "run_id": state.lease.run_id,
                    "execution_id": state.lease.execution_id,
                    "method": method,
                    "target_url": target_url,
                    "blocked_reason": "imds_or_private_network",
                    "status": 403,
                }
            )
            return self._json_error(403, "egress_blocked", str(exc))

        active_binding: SecretBinding | None = None
        if secret_id is not None:
            active_binding = state.binding_map.get((secret_id, norm_host, (scheme, port), inject_target))
            if active_binding is None:
                with self._lock:
                    state.security_violations.append(f"secret_leak:{secret_id}@{norm_host}")
                self._record_audit(
                    {
                        "ts": time.time(),
                        "run_id": state.lease.run_id,
                        "execution_id": state.lease.execution_id,
                        "method": method,
                        "target_url": target_url,
                        "blocked_reason": "secret_binding_mismatch",
                        "status": 403,
                    }
                )
                return self._json_error(403, "ErrSecretLeak", "Secret binding mismatch")

        outbound_headers = _filter_outbound_headers(
            headers,
            extra_drop=frozenset({"authorization", "proxy-authorization", "host", "content-length"}),
        )
        current_url = target_url
        injected_secrets: list[str] = []
        injected_header_lower: str | None = None
        injected_query_param: str | None = None
        if active_binding is not None:
            injected_secrets.append(active_binding.secret_value)
            if active_binding.inject_target == "header":
                injected_header_lower = active_binding.header_name.lower()
                outbound_headers = [(k, v) for k, v in outbound_headers if k.lower() != injected_header_lower]
                outbound_headers.append(
                    (active_binding.header_name, f"{active_binding.value_prefix}{active_binding.secret_value}")
                )
            else:
                injected_query_param = active_binding.query_param
                current_url = append_query_param(current_url, active_binding.query_param, active_binding.secret_value)

        origin_0 = (scheme, norm_host, port)
        current_method = method
        current_body = body

        for _ in range(6):
            try:
                cur_scheme, cur_raw_host, cur_norm_host, cur_port = extract_raw_host_port(current_url)
                if is_blocked_egress_host(cur_raw_host, allow_loopback=state.lease.allow_loopback_upstream):
                    raise ErrEgressBlocked("imds_or_private_network")
            except (ErrEgressBlocked, ValueError) as exc:
                with self._lock:
                    state.security_violations.append(str(exc))
                self._record_audit(
                    {
                        "ts": time.time(),
                        "run_id": state.lease.run_id,
                        "execution_id": state.lease.execution_id,
                        "method": current_method,
                        "final_url": current_url,
                        "blocked_reason": "imds_or_private_network",
                        "status": 403,
                    },
                    secrets_to_redact=injected_secrets,
                )
                return self._json_error(403, "egress_blocked", str(exc))

            if not state.allowed_domains or cur_norm_host not in state.allowed_domains:
                with self._lock:
                    state.security_violations.append(f"domain_not_allowlisted:{cur_norm_host}")
                self._record_audit(
                    {
                        "ts": time.time(),
                        "run_id": state.lease.run_id,
                        "execution_id": state.lease.execution_id,
                        "method": current_method,
                        "final_url": current_url,
                        "blocked_reason": "domain_not_allowed",
                        "status": 403,
                    },
                    secrets_to_redact=injected_secrets,
                )
                return self._json_error(403, "egress_blocked", f"Domain {cur_norm_host!r} not in lease allowlist")

            try:
                connect_addr = resolve_and_verify_ip(
                    cur_norm_host,
                    cur_port,
                    allow_loopback=state.lease.allow_loopback_upstream,
                )
                status, resp_headers, resp_body = send_upstream_once(
                    method=current_method,
                    target_url=current_url,
                    connect_addr=connect_addr,
                    scheme=cur_scheme,
                    norm_host=cur_norm_host,
                    port=cur_port,
                    headers=outbound_headers,
                    body=current_body,
                    timeout=30.0,
                )
            except ErrEgressBlocked as exc:
                with self._lock:
                    state.security_violations.append(str(exc))
                self._record_audit(
                    {
                        "ts": time.time(),
                        "run_id": state.lease.run_id,
                        "execution_id": state.lease.execution_id,
                        "method": current_method,
                        "final_url": current_url,
                        "blocked_reason": "imds_or_private_network",
                        "status": 403,
                    },
                    secrets_to_redact=injected_secrets,
                )
                return self._json_error(403, "egress_blocked", str(exc))
            except Exception as exc:
                self._record_audit(
                    {
                        "ts": time.time(),
                        "run_id": state.lease.run_id,
                        "execution_id": state.lease.execution_id,
                        "method": current_method,
                        "final_url": current_url,
                        "error": str(exc),
                        "status": 502,
                    },
                    secrets_to_redact=injected_secrets,
                )
                return self._json_error(502, "upstream_error", f"Proxy request failed: {exc}")

            location = next((v.strip() for k, v in resp_headers if k.lower() == "location"), "")
            if status in REDIRECT_STATUSES and location:
                next_url = urllib.parse.urljoin(current_url, location)
                try:
                    next_scheme, _, next_norm_host, next_port = extract_raw_host_port(next_url)
                except ValueError as exc:
                    return self._json_error(502, "invalid_redirect", str(exc))
                next_origin = (next_scheme, next_norm_host, next_port)
                if next_origin != origin_0:
                    extra = (injected_header_lower,) if injected_header_lower is not None else ()
                    outbound_headers = strip_cross_origin_headers(
                        outbound_headers,
                        origin_0,
                        next_origin,
                        extra_headers=extra,
                    )
                    if injected_query_param is not None:
                        next_url = strip_query_param(next_url, injected_query_param)
                if status == 303 or (status in (301, 302) and current_method not in ("GET", "HEAD")):
                    current_method = "GET"
                    current_body = b""
                    outbound_headers = [
                        (k, v) for k, v in outbound_headers if k.lower() not in ("content-length", "content-type")
                    ]
                current_url = next_url
                continue

            self._record_audit(
                {
                    "ts": time.time(),
                    "run_id": state.lease.run_id,
                    "execution_id": state.lease.execution_id,
                    "method": current_method,
                    "final_url": current_url,
                    "blocked_reason": None,
                    "status": status,
                },
                secrets_to_redact=injected_secrets,
            )
            if injected_secrets:
                redacted = redact_secrets(resp_body, injected_secrets)
                resp_body = redacted if isinstance(redacted, bytes) else redacted.encode("utf-8")
                resp_headers = [
                    (k, str(redact_secrets(v, injected_secrets)))
                    for k, v in resp_headers
                    if k.lower() not in HOP_BY_HOP_HEADERS and k.lower() != "content-length"
                ]
            return status, resp_headers, resp_body

        return self._json_error(502, "too_many_redirects", "Exceeded redirect limit")
