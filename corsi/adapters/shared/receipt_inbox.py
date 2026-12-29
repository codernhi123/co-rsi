# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Authenticated, durable inbox for task receipts; never advances orchestration."""

import hmac
import json
import os
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock, Thread


class ReceiptInbox:
    def __init__(self, directory, job_id, token, *, max_bytes=2097152):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.job_id, self.token, self.max_bytes = job_id, token, max_bytes
        self.lock = Lock()

    def accept(self, token, raw):
        if not hmac.compare_digest(token, self.token):
            raise PermissionError("Invalid receipt token")
        if len(raw) > self.max_bytes:
            raise ValueError("Receipt exceeds size limit")
        value = json.loads(raw)
        if not isinstance(value, dict) or value.get("job_id") != self.job_id:
            raise ValueError("Receipt identity mismatch")
        canonical = json.dumps(value, sort_keys=True).encode()
        path = self.directory / "received.json"
        with self.lock:
            if path.exists():
                if json.dumps(json.loads(path.read_bytes()), sort_keys=True).encode() != canonical:
                    raise ValueError("Conflicting receipt for the same job")
            else:
                from corsi.substrate.json_io import write_json_atomic

                # Acknowledgement follows durable publication, never the reverse.
                write_json_atomic(path, value)
                if os.name == "posix":
                    descriptor = os.open(path.parent, os.O_RDONLY, mode=0o700)
                    try:
                        os.fsync(descriptor)
                    finally:
                        os.close(descriptor)
        return value

    def read(self):
        path = self.directory / "received.json"
        return json.loads(path.read_bytes()) if path.exists() else None


@contextmanager
def serve(inbox):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def receive_receipt(self):
            self.connection.settimeout(10)
            try:
                if self.path != "/receipt":
                    self.send_error(404)
                    return
                size = int(self.headers.get("Content-Length", "-1"))
                if not 0 <= size <= inbox.max_bytes:
                    raise ValueError("Invalid receipt length")
                inbox.accept(self.headers.get("Authorization", "").removeprefix("Bearer "), self.rfile.read(size))
            except PermissionError:
                self.send_error(403)
            except (ValueError, TypeError):
                self.send_error(409)
            except OSError:
                self.send_error(503)
            else:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"accepted")

        # BaseHTTPRequestHandler dispatches HTTP verbs by their exact spelling.
        do_POST = receive_receipt

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
