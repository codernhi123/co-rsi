# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Local JSON transport shared by the Web and Agent services."""

import json
from functools import partialmethod
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    request_queue_size = 64


class JsonHandler(BaseHTTPRequestHandler):
    """Reject cross-origin browser access before parsing requests."""

    def trusted(self):
        hosts = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
        origin = self.headers.get("Origin")
        return self.headers.get("Host") in hosts and (
            not origin or origin in {f"http://{host}" for host in hosts}
        )

    def body(self):
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 <= size <= 2_000_000:
            raise ValueError("请求体超过大小限制")
        value = json.loads(self.rfile.read(size) or b"{}")
        if not isinstance(value, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return value

    def reply(self, value, status=200):
        self.bytes(json.dumps(value, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8", status)

    def bytes(self, data, content_type, status=200):
        headers = {
            "Content-Type": content_type,
            "Content-Length": str(len(data)),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        }
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def begin_sse(self):
        self._sse_started = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True
        self.wfile.flush()

    def send_sse(self, event, data):
        payload = json.dumps(data, ensure_ascii=False)
        self.wfile.write(f"event: {event}\ndata: {payload}\n\n".encode())
        self.wfile.flush()

    def send_sse_comment(self, comment="ping"):
        self.wfile.write(f": {comment}\n\n".encode())
        self.wfile.flush()

    def log_message(self, *_args):
        pass

    def handle_request(self, method):
        self._sse_started = False
        if not self.trusted():
            self.reply(dict(success=False, code="ORIGIN_INVALID", error="仅接受本地同源请求"), 403)
            return
        try:
            parsed = urlsplit(self.path)
            self.route(method, parsed, self.body() if method == "POST" else {})
        except (ValueError, OSError, RuntimeError, KeyError, TypeError) as error:
            if getattr(self, "_sse_started", False):
                return
            self.reply(dict(success=False, code=getattr(error, "code", "REQUEST_FAILED"), error=str(error)), 400)

    # Bind the callback names required by BaseHTTPRequestHandler to one dispatcher.
    do_GET = partialmethod(handle_request, "GET")
    do_POST = partialmethod(handle_request, "POST")
