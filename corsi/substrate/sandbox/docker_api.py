# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Docker transport for the trusted Linux Broker only."""

import http.client
import json
import os
import socket
from contextlib import contextmanager, suppress

from .payload import MAX_INLINE_WIRE_BYTES


def _docker_socket_path() -> str:
    raw = os.environ.get("DOCKER_HOST", "").strip()
    if raw.startswith("unix://"):
        path = raw.removeprefix("unix://").strip()
        if path:
            return path
    return "/var/run/docker.sock"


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
            creating = method == "POST" and path.partition("?")[0] in ("/networks/create", "/containers/create")
            timeout = 12 if creating else 5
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
            raw = response.read(MAX_INLINE_WIRE_BYTES + 1)
            if len(raw) > MAX_INLINE_WIRE_BYTES:
                raise ValueError("Docker response exceeds sandbox limit")
            if not 200 <= response.status < 300:
                raise DockerError(response.status)
            return raw
        finally:
            connection.close()

    def json(self, method, path, body=None):
        raw = self.request(method, path, body)
        return json.loads(raw) if raw else {}
