# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Export opted-in Docker output to execution-owned Broker files."""

import base64
import hashlib
import http.client
import json
import os
import tarfile
import threading
from collections import deque
from pathlib import PurePosixPath
from urllib.parse import quote

from corsi.contracts.records import ExecutionArtifact
from corsi.substrate.storage._archive_storage import durable_publish, sync_directory

from .docker_api import DockerError
from .payload import ARTIFACT_CHUNK, MAX_INLINE_BYTES, TASK_DIRECTORY


class _Capture:
    def __init__(self, stream, limit):
        self.stream = stream
        self.limit = limit
        self.length = 0
        self.retained = 0
        self.digest = hashlib.sha256()

    def write(self, data):
        self.length += len(data)
        data = data[: self.limit - self.retained]
        if self.stream.write(data) != len(data):
            raise OSError("Incomplete execution artifact capture")
        self.retained += len(data)
        self.digest.update(data)

    def describe(self):
        complete = self.retained == self.length
        return dict(
            length=self.length,
            retained_bytes=self.retained,
            sha256=self.digest.hexdigest(),
            complete=complete,
            reason=None if complete else "size_limit",
        )


def _read_output(stream, *, capture=None, keep_tail=False):
    tail, size = deque(), 0
    for header in iter(lambda: stream.read(8), b""):
        if len(header) != 8 or header[0] not in (1, 2) or header[1:4] != b"\0\0\0":
            raise ValueError("Invalid Docker output frame")
        remaining = int.from_bytes(header[4:], "big")
        frame = bytearray(header) if keep_tail and remaining <= MAX_INLINE_BYTES - 8 else None
        while remaining:
            data = stream.read(min(remaining, ARTIFACT_CHUNK))
            if not data:
                raise ValueError("Incomplete Docker output frame")
            if capture is not None:
                capture.write(data)
            if frame is not None:
                frame.extend(data)
            remaining -= len(data)
        if frame is None:
            tail.clear()
            size = 0
            continue
        tail.append(frame)
        size += len(frame)
        while size > MAX_INLINE_BYTES or len(tail) > 10000:
            size -= len(tail.popleft())
    return b"".join(tail), size - 8 * len(tail)


def start_log_capture(engine, container, directory, *, timeout, limit):
    """Establish the Docker output stream before start; spool its bounded prefix."""
    directory.mkdir(mode=0o700, exist_ok=True)
    interrupters = []
    cancelled = threading.Event()
    connection = engine.stream(
        f"/containers/{container}/attach?stream=1&stdout=1&stderr=1",
        method="POST",
        timeout=timeout,
        on_connect=interrupters.append,
    )
    source = connection.__enter__()

    def drain():
        output = directory / "0.tmp"
        try:
            with output.open("wb", buffering=0) as stream:
                capture = _Capture(stream, limit)
                try:
                    _read_output(source, capture=capture)
                    if cancelled.is_set():
                        raise OSError("Task output capture was interrupted")
                    info = capture.describe()
                except (OSError, ValueError, http.client.HTTPException):
                    info = dict(capture.describe(), complete=False, reason="log_capture_interrupted", length=None)
                stream.flush()
                os.fsync(stream.fileno())
            output.replace(directory / "0")
            durable_publish(directory / "log.json", json.dumps(info).encode())
        finally:
            connection.__exit__(None, None, None)

    capture = threading.Thread(target=drain, daemon=True)
    try:
        capture.start()
    except BaseException:
        connection.__exit__(None, None, None)
        raise

    def cancel():
        cancelled.set()
        interrupters[0]()

    return capture, cancel


def _read_capture(directory):
    marker = directory / "log.json"
    if marker.is_file():
        return json.loads(marker.read_bytes())
    output = directory / "0"
    partial = directory / "0.tmp"
    if partial.is_file():
        partial.replace(output)
        sync_directory(directory)
    digest, retained = None, 0
    if output.is_file():
        digest = hashlib.sha256()
        with output.open("rb") as stream:
            for block in iter(lambda: stream.read(ARTIFACT_CHUNK), b""):
                digest.update(block)
                retained += len(block)
        digest = digest.hexdigest()
    return dict(
        complete=False,
        reason="log_capture_interrupted",
        retained_bytes=retained,
        length=None,
        sha256=digest,
    )


def _collect_file(engine, container, name, capture):
    path = PurePosixPath(TASK_DIRECTORY, name)
    # The stopped, owned Task cannot race the path checks and subsequent read.
    for part in [*reversed(path.parents[:-1]), path]:
        location = f"/containers/{container}/archive?path={quote(part.as_posix(), safe='')}"
        with engine.stream(location, method="HEAD") as stat:
            info = json.loads(base64.b64decode(stat.headers["X-Docker-Container-Path-Stat"]))
            if info["linkTarget"] or (part != path and not info["mode"] & (1 << 31)):
                raise ValueError("Execution artifact path includes a link or non-directory")
    with engine.stream(location) as stream:
        with tarfile.open(fileobj=stream, mode="r|") as archive:
            member = archive.next()
            if member is None or member.name != PurePosixPath(name).name or not member.isfile():
                raise ValueError("Execution artifact must be a regular file")
            data = archive.extractfile(member)
            while capture.length < min(member.size, capture.limit):
                block = data.read(min(ARTIFACT_CHUNK, capture.limit - capture.length))
                if not block:
                    raise ValueError("Incomplete Docker result file")
                capture.write(block)
            if member.size <= capture.limit and archive.next() is not None:
                raise ValueError("Unexpected Docker result entries")
            capture.length = member.size


def collect(engine, container, directory, requested, *, limit, inline=True) -> tuple[bytes, list[ExecutionArtifact]]:
    directory.mkdir(mode=0o700, exist_ok=True)
    log = _read_capture(directory)
    tail = b""
    try:
        with engine.stream(
            f"/containers/{container}/logs?stdout=1&stderr=1&tail=10000",
            timeout=30 if inline else 4,
        ) as stream:
            tail, tail_length = _read_output(stream, keep_tail=True)
    except (DockerError, http.client.HTTPException, OSError, ValueError):
        if inline:
            raise
    else:
        if log["complete"] and log["length"] < tail_length:
            log.update(complete=False, reason="log_capture_interrupted", length=None)
    artifacts = [dict(id=0, name="@logs", required=False, **log)]
    for index, (name, required) in enumerate(sorted(requested.items()), 1):
        temporary = directory / f"{index}.tmp"
        destination = directory / str(index)
        row = dict(id=index, name=name, required=required)
        try:
            with temporary.open("wb") as stream:
                capture = _Capture(stream, limit)
                _collect_file(engine, container, name, capture)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(destination)
            row.update(capture.describe())
        except (DockerError, http.client.HTTPException, OSError, ValueError, KeyError, tarfile.TarError) as exc:
            reason = "missing" if isinstance(exc, DockerError) and exc.status == 404 else "capture_failed"
            row.update(complete=False, reason=reason, length=None, retained_bytes=0, sha256=None)
        finally:
            temporary.unlink(missing_ok=True)
        artifacts.append(row)
    sync_directory(directory)
    sync_directory(directory.parent)
    return tail, artifacts
