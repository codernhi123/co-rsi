# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Docker transport for the trusted Linux Broker only."""

import http.client
import json
import os
import socket
from contextlib import contextmanager, suppress

from .payload import MAX_INLINE_WIRE_BYTES

DEFAULT_CONTROL_TIMEOUT = 10
DEFAULT_LIFECYCLE_TIMEOUT = 30
DEFAULT_ARCHIVE_TIMEOUT = 60
DEFAULT_COMMIT_TIMEOUT = 120


def _is_archive_request(verb: str, endpoint: str, *, archive: bool) -> bool:
    if archive:
        return True
    if verb not in ("GET", "PUT"):
        return False
    return endpoint.startswith("/containers/") and endpoint.endswith("/archive")


def _is_lifecycle_request(verb: str, endpoint: str) -> bool:
    if verb == "DELETE":
        return endpoint.startswith(("/containers/", "/images/", "/networks/"))
    if verb != "POST":
        return False
    if endpoint in ("/networks/create", "/containers/create"):
        return True
    return endpoint.startswith("/containers/") and endpoint.endswith("/start")


def _default_timeout(method: str, path: str, *, archive: bool = False) -> float:
    verb = method.upper()
    endpoint = path.partition("?")[0]
    if verb == "POST" and endpoint == "/commit":
        return DEFAULT_COMMIT_TIMEOUT
    if _is_archive_request(verb, endpoint, archive=archive):
        return DEFAULT_ARCHIVE_TIMEOUT
    if _is_lifecycle_request(verb, endpoint):
        return DEFAULT_LIFECYCLE_TIMEOUT
    return DEFAULT_CONTROL_TIMEOUT


def _docker_socket_path() -> str:
    raw = os.environ.get("DOCKER_HOST", "").strip()
    if raw.startswith("unix://"):
        path = raw.removeprefix("unix://").strip()
        if path:
            return path
    return "/var/run/docker.sock"


class DockerResponseTooLarge(ValueError):
    """A successful Docker response exceeded the bounded transport size."""


class DockerError(RuntimeError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"Docker operation failed (HTTP {status})")


class _Connection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(_docker_socket_path())


class DockerAPI:
    @staticmethod
    @contextmanager
    def stream(path, *, method="GET", timeout=30, on_connect=None):
        connection = _Connection("localhost", timeout=timeout)
        try:
            if on_connect is not None:
                connection.connect()
                transport = connection.sock

                def interrupt():
                    with suppress(OSError):
                        transport.shutdown(socket.SHUT_RDWR)

                on_connect(interrupt)
            connection.request(method, path)
            response = connection.getresponse()
            if not 200 <= response.status < 300:
                raise DockerError(response.status)
            yield response
        finally:
            connection.close()

    @staticmethod
    def request(method, path, body=None, *, archive=False, timeout=None):
        if timeout is None:
            timeout = _default_timeout(method, path, archive=archive)
        connection = _Connection("localhost", timeout=timeout)
        try:
            payload = body if archive else json.dumps(body).encode() if body is not None else None
            connection.request(
                method,
                path,
                payload,
                {"Content-Type": "application/x-tar" if archive else "application/json"},
            )
            response = connection.getresponse()
            if not 200 <= response.status < 300:
                raise DockerError(response.status)
            raw = response.read(MAX_INLINE_WIRE_BYTES + 1)
            if len(raw) > MAX_INLINE_WIRE_BYTES:
                raise DockerResponseTooLarge("Docker response exceeds sandbox limit")
            return raw
        finally:
            connection.close()

    def json(self, method, path, body=None, *, timeout=None):
        raw = self.request(method, path, body, timeout=timeout)
        return json.loads(raw) if raw else {}
