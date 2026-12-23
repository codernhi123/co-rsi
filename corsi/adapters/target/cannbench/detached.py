# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Detached remote evaluation with push receipts and short-query reconciliation."""

import hashlib
import json
import os
import posixpath
import secrets
import select
import shlex
import socket
import time
from pathlib import Path
from threading import Thread

from corsi.adapters.shared.receipt_inbox import ReceiptInbox, serve
from corsi.contracts.benchmark import AdapterError


def valid_completion(proof, nonce):
    return (
        isinstance(proof, dict)
        and proof.get("protocol_version") == 1
        and proof.get("nonce") == nonce
        and proof.get("subreaper") is True
        and proof.get("cleanup_confirmed") is True
        and proof.get("remaining_pids") == []
        and type(proof.get("code")) is int
        and isinstance(proof.get("timed_out"), bool)
        and isinstance(proof.get("cancelled"), bool)
    )


def connect(config, timeout):
    import paramiko

    client = paramiko.SSHClient()
    client.load_system_host_keys()
    client.set_missing_host_key_policy(paramiko.RejectPolicy())
    password = os.environ.get(config.get("password_env", ""))
    if config.get("password_env") and not password:
        raise AdapterError("SSH password environment variable is not set", fatal=True)
    try:
        client.connect(
            config["ssh_host"],
            username=config["ssh_user"] or None,
            password=password,
            timeout=timeout,
            auth_timeout=timeout,
            banner_timeout=timeout,
            allow_agent=not bool(password),
            look_for_keys=not bool(password),
        )
    except BaseException:
        client.close()
        raise
    return client


class CallbackRoute:
    """Reverse forwarding exposes only a remote loopback port, never a public listener.

    Losing this control channel cannot terminate the detached evaluation. Polling
    retrieves the same immutable receipt while the callback route reconnects.
    """

    def __init__(self, config, address):
        self.config, self.address = config, address
        self.client, self.port = None, 0

    def ensure(self, timeout=10):
        if self.client is not None and self.client.get_transport().is_active():
            return
        self.close()
        client = connect(self.config, timeout)

        def forward(channel, origin, server):
            def relay():
                local = None
                try:
                    local = socket.create_connection(self.address, timeout=5)
                    while True:
                        ready, _, _ = select.select([channel, local], [], [], 2)
                        for source in ready:
                            data = source.recv(65536)
                            if not data:
                                return
                            (local if source is channel else channel).sendall(data)
                except (OSError, EOFError):
                    pass
                finally:
                    channel.close()
                    if local is not None:
                        local.close()

            Thread(target=relay, daemon=True).start()

        try:
            self.port = client.get_transport().request_port_forward("127.0.0.1", self.port, handler=forward)
        except BaseException:
            client.close()
            raise
        self.client = client

    def close(self):
        if self.client is not None:
            self.client.close()
            self.client = None


def dispatch(benchmark, workspace, config, values, script, *, timeout):
    from corsi.adapters.shared import remote_task
    from corsi.adapters.target.cannbench import remote_job
    from corsi.adapters.target.cannbench.client import _remote_uncertain, _ssh, _ssh_binary

    nonce = values["nonce"]
    directory = f"{values['remote_reports']}/.corsi-task-{nonce}"
    deadline = time.monotonic() + timeout
    token = secrets.token_urlsafe(32)
    inbox = ReceiptInbox(workspace / "receipt-inbox", nonce, token, max_bytes=16777216)
    job_ref = benchmark.write_evidence(
        f"cannbench/{workspace.name}-remote-task.json",
        json.dumps(
            dict(protocol_version=1, job_id=nonce, directory=directory, transport="detached", timeout=timeout)
        ).encode(),
    )
    route = None
    received = None
    delivery = "push"
    with serve(inbox) as address:
        import paramiko

        route = CallbackRoute(config, address)
        try:
            route.ensure(timeout=min(10, max(0.1, timeout / 4)))
            callback = f"http://127.0.0.1:{route.port}/receipt"
        except (OSError, ValueError, paramiko.SSHException):
            # Push is optional for correctness, not for durable receipt storage.
            callback = "http://127.0.0.1:1/receipt"
        cleanup = min(5, max(2, timeout * 0.05))
        request = dict(
            job_id=nonce,
            worker=Path(remote_task.__file__).read_text(),
            supervisor=Path(remote_job.__file__).read_text(),
            callback_url=callback,
            callback_token=token,
            result_directory=values["remote_reports"],
            result_globs=[
                benchmark.config.get("report_glob", "**/cann_final_eval_*.json"),
                benchmark.config.get("fallback_glob", "**/*_eval_*.json"),
            ],
            timeout=max(0.01, deadline - time.monotonic() - cleanup - 12),
            execution=dict(nonce=nonce, script=script, cleanup_timeout=cleanup),
        )
        submit = (
            "python3 -c " + shlex.quote(Path(remote_task.__file__).read_text()) + " submit " + shlex.quote(directory)
        )
        control = "python3 " + shlex.quote(posixpath.join(directory, "worker.py"))
        payload = json.dumps(request).encode()
        expected_identity = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
        benchmark.write_evidence(
            f"cannbench/{workspace.name}-remote-task-identity.json",
            json.dumps(dict(job_id=nonce, directory=directory, request_identity=expected_identity)).encode(),
        )
        cancel_sent = False
        submitted = False
        last_query = -float("inf")
        try:
            while time.monotonic() < deadline:
                received = inbox.read()
                if received is not None:
                    break
                left = deadline - time.monotonic()
                if left <= 10 and not cancel_sent:
                    try:
                        _ssh(config, control + " cancel " + shlex.quote(directory), timeout=min(3, left))
                        cancel_sent = True
                    except AdapterError:
                        pass
                if time.monotonic() - last_query >= config.get("receipt_poll_interval", 5):
                    last_query = time.monotonic()
                    try:
                        if not submitted:
                            reply = _ssh_binary(config, submit, timeout=min(10, left), data=payload)
                            submitted = not reply["timed_out"] and reply["code"] == 0
                        reply = _ssh(
                            config,
                            control + " collect " + shlex.quote(directory),
                            timeout=min(5, max(0.1, deadline - time.monotonic())),
                        )
                        if reply["code"] == 0 and not reply["timed_out"]:
                            state = json.loads(reply["stdout"])
                            if state.get("status") == "completed":
                                received = inbox.accept(token, json.dumps(state["receipt"]).encode())
                                delivery = "pull-reconciliation"
                                try:
                                    _ssh(
                                        config,
                                        control + " ack " + shlex.quote(directory),
                                        timeout=min(3, max(0.1, deadline - time.monotonic())),
                                    )
                                except AdapterError:
                                    pass  # Outbox remains durable and may retry delivery.
                                break
                    except AdapterError as exc:
                        if exc.fatal:
                            raise
                    except (ValueError, OSError):
                        pass
                    if route.port and (route.client is None or not route.client.get_transport().is_active()):
                        try:
                            route.ensure(timeout=min(2, max(0.1, deadline - time.monotonic())))
                        except (OSError, ValueError, paramiko.SSHException):
                            pass
                time.sleep(min(0.2, max(0, deadline - time.monotonic())))
        finally:
            if route is not None:
                route.close()
    proof = received.get("completion") if isinstance(received, dict) else None
    if not received or received.get("protocol_version") != 1 or received.get("request_identity") != expected_identity:
        raise _remote_uncertain(benchmark, workspace, job_ref)
    if not valid_completion(proof, nonce):
        raise _remote_uncertain(benchmark, workspace, job_ref)
    reference = benchmark.write_evidence(
        f"cannbench/{workspace.name}-remote-completion.json", json.dumps(proof).encode()
    )
    result = dict(
        code=proof["code"],
        timed_out=proof["timed_out"] or proof["cancelled"],
        stdout=received.get("stdout", ""),
        stderr=received.get("stderr", ""),
        remote_completion=reference,
        transport_mode="detached",
        receipt_delivery=delivery,
    )
    if "report_bundle" in received:
        result["remote_report_bundle"] = received["report_bundle"]
    return result
