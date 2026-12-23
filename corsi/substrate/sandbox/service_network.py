# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Broker-authorized TCP destinations on the isolated task network."""

import json
import os
import select
import socket
from contextlib import ExitStack, contextmanager
from socketserver import BaseRequestHandler, ThreadingTCPServer
from threading import BoundedSemaphore, Thread
from urllib.parse import urlsplit

from corsi.substrate.configuration import text
from corsi.substrate.sandbox.egress.guard import is_blocked_egress_host, normalize_fqdn


def web_options(config):
    """Resolve configured web tool service URLs and credentials from environment variables."""
    options = {}
    for field in ("fetch_url", "search_url", "api_key"):
        reference = f"web_{field}_env"
        env_name = config.get(reference)
        if env_name is not None:
            options[field] = text(os.environ.get(env_name), reference)
    return options


def service_routes(urls):
    routes = {}
    for index, (name, address) in enumerate(sorted(urls.items()), start=18080):
        url = urlsplit(address)
        if not url.hostname or url.username is not None:
            raise ValueError(f"Invalid configured service endpoint {name}")
        host = normalize_fqdn(url.hostname)
        if is_blocked_egress_host(host, allow_loopback=True):
            raise ValueError(f"Blocked service endpoint host {name}: {host}")
        local = host in {"localhost", "127.0.0.1", "::1", "host.docker.internal"}
        valid_scheme = url.scheme == "https" or (url.scheme == "http" and local)
        has_query_or_fragment = bool(url.query or url.fragment)
        if not valid_scheme or has_query_or_fragment:
            raise ValueError(f"Invalid configured service endpoint {name}")
        routes[name] = (index, host, url.port or (443 if url.scheme == "https" else 80))
    return routes


def task_service_config():
    return json.loads(os.environ.pop("CORSI_TASK_SERVICES", "{}"))


@contextmanager
def forward_services(interface, routes, timeout):
    """Forward bytes to fixed destinations. The caller owns HTTP and TLS."""
    with ExitStack() as cleanup:
        for port, host, upstream_port in routes:
            server = _listen(interface, port, host, upstream_port, timeout)
            cleanup.callback(server.server_close)
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
            thread.start()
            cleanup.callback(thread.join)
            cleanup.callback(server.shutdown)
        yield


def _listen(interface, port, host, upstream_port, timeout):
    # Pin DNS results before accepting candidate traffic.
    destinations = socket.getaddrinfo(host, upstream_port, type=socket.SOCK_STREAM)
    slots = BoundedSemaphore(8)

    class Relay(BaseRequestHandler):
        def handle(self):
            if not slots.acquire(blocking=False):
                return
            try:
                for family, kind, protocol, _, address in destinations:
                    with socket.socket(family, kind, protocol) as upstream:
                        upstream.settimeout(timeout)
                        try:
                            upstream.connect(address)
                        except OSError:
                            continue
                        self.copy(upstream)
                        return
            except OSError:
                pass
            finally:
                slots.release()

        def copy(self, upstream):
            self.request.settimeout(timeout)
            peers = {self.request: upstream, upstream: self.request}
            while peers:
                ready, _, _ = select.select(list(peers), [], [], timeout)
                if not ready:
                    return
                for sender in ready:
                    peer = peers.get(sender)
                    if peer is None:
                        continue
                    chunk = sender.recv(65536)
                    if chunk:
                        peer.sendall(chunk)
                    else:
                        del peers[sender]
                        peer.shutdown(socket.SHUT_WR)

    class Server(ThreadingTCPServer):
        daemon_threads = True

    return Server((interface, port), Relay)
