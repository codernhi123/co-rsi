# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared anti-CVE HTTP/HTTPS egress transport, DNS-pinned TLS, and CONNECT tunnel relay."""

from __future__ import annotations

import http.client
import select
import socket
import urllib.parse
from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler

from .guard import ErrEgressBlocked, is_blocked_ip, parse_ip_literal

REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)


def strip_query_param(url: str, param_name: str) -> str:
    """Remove all occurrences of param_name from url's query string."""
    parsed = urllib.parse.urlsplit(url)
    if not parsed.query:
        return url
    pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    filtered = [(k, v) for k, v in pairs if k != param_name]
    new_query = urllib.parse.urlencode(filtered)
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, new_query, parsed.fragment))


def append_query_param(url: str, param_name: str, value: str) -> str:
    """Append a query parameter to url cleanly."""
    parsed = urllib.parse.urlsplit(url)
    pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    pairs.append((param_name, value))
    new_query = urllib.parse.urlencode(pairs)
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, new_query, parsed.fragment))


def resolve_and_verify_ip(host: str, port: int, *, allow_loopback: bool) -> str:
    """Resolve host and verify every returned IP against IMDS/private/loopback policy."""
    ip = parse_ip_literal(host)
    if ip is not None:
        if is_blocked_ip(ip, allow_loopback=allow_loopback):
            raise ErrEgressBlocked("imds_or_private_network")
        return str(ip)
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not infos:
        raise OSError(f"DNS resolution returned no addresses for {host!r}")
    resolved_addrs: list[str] = []
    for info in infos:
        addr = info[4][0]
        resolved_ip = parse_ip_literal(addr)
        if resolved_ip is None or is_blocked_ip(resolved_ip, allow_loopback=allow_loopback):
            raise ErrEgressBlocked("imds_or_private_network")
        resolved_addrs.append(str(resolved_ip))
    return resolved_addrs[0]


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection connecting TCP to verified IP while verifying TLS against norm_host."""

    def __init__(self, connect_addr: str, port: int, *, sni_host: str, timeout: float = 15.0) -> None:
        super().__init__(sni_host, port, timeout=timeout)
        self._connect_addr = connect_addr

    def connect(self) -> None:
        sock = socket.create_connection((self._connect_addr, self.port), self.timeout, self.source_address)
        if self._tunnel_host:
            self.sock = sock
            self._tunnel()
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def send_upstream_once(
    *,
    method: str,
    target_url: str,
    connect_addr: str,
    scheme: str,
    norm_host: str,
    port: int,
    headers: Sequence[tuple[str, str]],
    body: bytes,
    timeout: float = 15.0,
) -> tuple[int, list[tuple[str, str]], bytes]:
    """Send a single HTTP(S) request directly to the DNS-verified IP address."""
    parsed = urllib.parse.urlsplit(target_url)
    path_query = parsed.path or "/"
    if parsed.query:
        path_query = f"{path_query}?{parsed.query}"

    default_port = 443 if scheme == "https" else 80
    host_header = norm_host if port == default_port else f"{norm_host}:{port}"

    conn: http.client.HTTPConnection
    if scheme == "https":
        conn = _PinnedHTTPSConnection(connect_addr, port, sni_host=norm_host, timeout=timeout)
    else:
        conn = http.client.HTTPConnection(connect_addr, port, timeout=timeout)

    out_headers: dict[str, str] = {"Host": host_header, "Connection": "close"}
    for key, value in headers:
        if key.lower() == "content-length":
            continue
        out_headers[key] = value
    if body or method in ("POST", "PUT", "PATCH"):
        out_headers["Content-Length"] = str(len(body))

    try:
        conn.request(method, path_query, body=body if body else None, headers=out_headers)
        resp = conn.getresponse()
        resp_body = resp.read()
        resp_headers = list(resp.getheaders())
        return resp.status, resp_headers, resp_body
    finally:
        conn.close()


def relay_connect_tunnel(
    handler: BaseHTTPRequestHandler,
    connect_addr: str,
    port: int,
    *,
    timeout: float = 15.0,
) -> None:
    """Establish an HTTP CONNECT tunnel to the verified IP and relay bytes bidirectionally."""
    upstream = socket.create_connection((connect_addr, port), timeout=timeout)
    try:
        handler.send_response(200, "Connection Established")
        handler.end_headers()
        handler.close_connection = True
        client_sock = handler.connection
        sockets = (client_sock, upstream)
        while True:
            readable, _, exceptional = select.select(sockets, (), sockets, timeout)
            if exceptional or not readable:
                break
            done = False
            for sock in readable:
                peer = upstream if sock is client_sock else client_sock
                chunk = sock.recv(65536)
                if not chunk:
                    done = True
                    break
                peer.sendall(chunk)
            if done:
                break
    finally:
        upstream.close()
