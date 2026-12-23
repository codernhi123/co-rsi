# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Trusted loopback transport for native Worker calls; no SDK/algorithm replacement."""

import math
import socket
import threading
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

from corsi.substrate.process.supervision import bypass_child_loopback_proxy
from corsi.substrate.sandbox.gateways.chat import Gateway, handler


@contextmanager
def worker_gateway(llm, max_calls, timeout, *, downstream_sse=False, settlement_timeout=30):
    """Yield routed config/audit; the same audit is settled and safe after exit.

    A disconnected Worker cannot start another call. Requests already dispatched
    may finish billing within settlement_timeout; unresolved ones stay unknown.
    """
    policy_error = "Invalid Worker gateway settlement or transport policy"
    if not isinstance(downstream_sse, bool) or isinstance(settlement_timeout, bool):
        raise ValueError(policy_error)
    if (
        not isinstance(settlement_timeout, (int, float))
        or not math.isfinite(settlement_timeout)
        or settlement_timeout < 0
    ):
        raise ValueError(policy_error)

    class WorkerServer(ThreadingHTTPServer):
        daemon_threads = True
        block_on_close = False

        def __init__(self, *args):
            super().__init__(*args)
            self.client_lock = threading.Lock()
            self.clients = set()

        def process_request(self, request, client_address):
            with self.client_lock:
                self.clients.add(request)
            try:
                super().process_request(request, client_address)
            except Exception:
                with self.client_lock:
                    self.clients.discard(request)
                raise

        def process_request_thread(self, request, client_address):
            try:
                super().process_request_thread(request, client_address)
            finally:
                with self.client_lock:
                    self.clients.discard(request)

        def close_clients(self):
            with self.client_lock:
                clients = tuple(self.clients)
            for client in clients:
                try:
                    client.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                client.close()

    with TemporaryDirectory(prefix="corsi-worker-gateway-") as temporary:
        gateway = Gateway(
            dict(
                llm=llm,
                max_calls=max_calls,
                timeout=timeout,
                upstream_stream=True,
                downstream_sse=downstream_sse,
            ),
            Path(temporary) / "audit.json",
        )
        with WorkerServer(("127.0.0.1", 0), handler(gateway)) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs=dict(poll_interval=0.01), daemon=True)
            thread.start()
            try:
                with bypass_child_loopback_proxy():
                    yield (
                        dict(
                            llm,
                            base_url=f"http://127.0.0.1:{server.server_port}/v1",
                            api_key="worker-local-placeholder",
                        ),
                        gateway.audit,
                    )
            finally:
                gateway.stop_dispatch()
                server.shutdown()
                thread.join(timeout=2)
                gateway.settle(settlement_timeout)
                server.close_clients()
