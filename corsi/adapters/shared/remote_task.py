# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Standalone POSIX durable task spool, transported to a remote host over stdin.

SSH only submits/queries this spool. The detached worker owns the deadline and
invokes the supplied supervisor, then retries its immutable receipt outbox.
"""

import base64
import fcntl
import gzip
import hashlib
import io
import json
import os
import signal
import subprocess
import sys
import tarfile
import time
import urllib.request
from pathlib import Path


def write(path, value):
    temporary = path.with_suffix(".tmp-" + str(os.getpid()))
    with temporary.open("w") as stream:
        json.dump(value, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    fd = os.open(path.parent, os.O_RDONLY, mode=0o700)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read(path):
    return json.loads(path.read_text())


def submit(directory, request):
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (directory / "submit.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        identity = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
        saved = directory / "request.json"
        if saved.exists():
            if read(saved)["identity"] != identity:
                raise ValueError("Conflicting task submission")
        else:
            request = dict(request, identity=identity, deadline=time.time() + request["timeout"])
            write(saved, request)
            (directory / "supervisor.py").write_text(request["supervisor"])
            (directory / "worker.py").write_text(request["worker"])
        # Multiple launchers are safe: worker holds run.lock before ANY execution.
        # A missing running marker cannot establish that a previous launch failed.
        if not (directory / "result.json").exists():
            with (directory / "controller.log").open("ab", buffering=0) as log:
                subprocess.Popen(
                    [sys.executable, str(directory / "worker.py"), "work", str(directory)],
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                    start_new_session=True,
                    close_fds=True,
                )
    return dict(job_id=request["job_id"], accepted=True)


def collect(directory):
    path = directory / "result.json"
    if not path.exists() and (directory / "completion.json").exists():
        write(path, envelope(directory, read(directory / "request.json")))
    if not path.exists():
        return dict(status="pending")
    value = read(path)
    return dict(status="completed", receipt=value)


def envelope(directory, request):
    def tail(name):
        with (directory / name).open("rb") as stream:
            stream.seek(max(0, os.fstat(stream.fileno()).st_size - 262144))
            return stream.read().decode("utf8", "replace")

    value = dict(
        protocol_version=1,
        job_id=request["job_id"],
        request_identity=request["identity"],
        completion=read(directory / "completion.json"),
        stdout=tail("stdout.log"),
        stderr=tail("stderr.log"),
    )
    root = request.get("result_directory")
    if root:
        root = Path(root)
        matches = set()
        for pattern in request.get("result_globs", []):
            for path in root.glob(pattern):
                if not path.is_file() or path.is_symlink():
                    continue
                if not any(part.startswith(".corsi-") for part in path.relative_to(root).parts):
                    matches.add(path)
        paths = sorted(matches)
        if paths and sum(p.stat().st_size for p in paths) <= 8388608:
            data = io.BytesIO()
            with gzip.GzipFile(fileobj=data, mode="wb", mtime=0) as compressed:
                with tarfile.open(fileobj=compressed, mode="w") as archive:
                    for path in paths:
                        archive.add(path, arcname=path.relative_to(root).as_posix(), recursive=False)
            raw = data.getvalue()
            value["report_bundle"] = dict(
                encoding="tar+gzip+base64", sha256=hashlib.sha256(raw).hexdigest(), data=base64.b64encode(raw).decode()
            )
    return value


def work(directory):
    with (directory / "run.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        if (directory / "result.json").exists():
            return
        # This marker precedes Popen. If a controller crashes after this point,
        # re-dispatch must reconcile the original execution, never start another.
        if (directory / "started.json").exists():
            return
        request = read(directory / "request.json")
        write(directory / "started.json", dict(job_id=request["job_id"], pid=os.getpid()))
        remaining = request["deadline"] - time.time()
        supervision = dict(request["execution"], timeout=max(0.01, remaining))
        supervision["receipt"] = str(directory / "completion.json")
        cancelled = False

        def cancel(signum, frame):
            nonlocal cancelled
            cancelled = True

        for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            signal.signal(number, cancel)
        with (directory / "stdout.log").open("wb") as out, (directory / "stderr.log").open("wb") as err:
            if remaining <= 0 or (directory / "cancel.json").exists():
                supervision["script"] = "exit 124"
            child = subprocess.Popen(
                [sys.executable, str(directory / "supervisor.py"), json.dumps(supervision)],
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
            )
            stop_sent = False
            while child.poll() is None:
                if (cancelled or (directory / "cancel.json").exists()) and not stop_sent:
                    child.terminate()
                    stop_sent = True
                time.sleep(0.1)
        proof_path = directory / "completion.json"
        if not proof_path.exists():
            # No proof is not a completed task, even if the controller returned.
            write(directory / "uncertain.json", dict(code=child.returncode))
            return
        result = envelope(directory, request)
        write(directory / "result.json", result)
        # Persist before pushing. An unavailable callback never re-executes work.
        expires = time.monotonic() + 300
        while not (directory / "ack.json").exists() and time.monotonic() < expires:
            try:
                message = urllib.request.Request(
                    request["callback_url"],
                    data=json.dumps(result).encode(),
                    method="POST",
                    headers={
                        "Authorization": "Bearer " + request["callback_token"],
                        "Content-Type": "application/json",
                    },
                )
                with urllib.request.urlopen(message, timeout=5) as response:
                    if response.status == 200:
                        write(directory / "ack.json", dict(accepted=True))
            except (OSError, ValueError):
                pass
            if not (directory / "ack.json").exists():
                time.sleep(1)


def _main():
    os.umask(0o077)
    action, location = sys.argv[1:3]
    directory = Path(location).resolve()
    if action == "submit":
        result = submit(directory, json.load(sys.stdin))
    elif action == "collect":
        result = collect(directory)
    elif action == "cancel":
        write(directory / "cancel.json", dict(cancelled=True))
        result = dict(cancel_requested=True)
    elif action == "ack":
        write(directory / "ack.json", dict(accepted=True))
        result = dict(acknowledged=True)
    elif action == "work":
        work(directory)
        result = {}
    else:
        raise ValueError("Unknown task operation")
    json.dump(result, sys.stdout)


if __name__ == "__main__":
    _main()
