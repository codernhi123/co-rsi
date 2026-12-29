# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bounded best-effort telemetry, rotated independently of formal facts."""

import json
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from corsi.substrate.storage._archive_storage import checked_path, encode_json


@dataclass(frozen=True)
class ObservationCursor:
    run_id: str
    stream: str = "observations"
    segment: int = 0
    offset: int = 0


class ObservationGap(ValueError):
    """A cursor references expired or incomplete observation bytes."""


class ObservationStream:
    def __init__(
        self,
        directory,
        run_id,
        *,
        batch_size=32,
        flush_interval=0.25,
        queue_bytes=1048576,
        segment_bytes=4194304,
        retained_segments=16,
    ):
        values = (batch_size, queue_bytes, segment_bytes, retained_segments)
        if any(type(value) is not int or value < 1 for value in values):
            raise ValueError("Observation limits must be positive integers")
        if type(flush_interval) not in (int, float) or not 0 < flush_interval <= 60:
            raise ValueError("Invalid observation flush interval")
        self.directory, self.run_id = Path(directory), run_id
        self.batch_size, self.flush_interval = batch_size, flush_interval
        self.queue_bytes, self.segment_bytes, self.retained_segments = (
            queue_bytes,
            segment_bytes,
            retained_segments,
        )
        self.pending, self.pending_bytes = deque(), 0
        self.dropped, self.failed = 0, False
        self.last_flush = time.monotonic()
        self.segment = None
        self.losses = []
        self._status_restored = False
        self._status_dirty = False
        self._identities = None
        self._lock = threading.RLock()

    def _segments(self):
        return sorted(self.directory.glob("events-[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9].jsonl"))

    def add(self, value):
        with self._lock:
            return self._add_locked(value)

    def _add_locked(self, value):
        if self.failed:
            self.dropped += 1
            self._status_dirty = True
            return False
        import hashlib

        def identity(event):
            return hashlib.sha256(encode_json({k: v for k, v in event.items() if k != "observed_at"})).hexdigest()

        if self._identities is None:
            self._identities = {}
            for path in self._segments():
                with checked_path(self.directory, path.name).open("rb") as stream:
                    for line in stream:
                        try:
                            previous = json.loads(line)
                            self._identities[previous["record_id"]] = identity(previous)
                        except (ValueError, KeyError):
                            continue
        key, digest = value.get("record_id"), identity(value)
        if key is not None and key in self._identities:
            if self._identities[key] != digest:
                raise ValueError(f"Observation identity conflict: {value.get('execution_id')}: {key}")
            return True
        payload = encode_json(value) + b"\n"
        if self.failed or len(payload) > self.queue_bytes or self.pending_bytes + len(payload) > self.queue_bytes:
            self.dropped += 1
            self._status_dirty = True
            return False
        if key is not None:
            self._identities[key] = digest
        self.pending.append(payload)
        self.pending_bytes += len(payload)
        if len(self.pending) >= self.batch_size or time.monotonic() - self.last_flush >= self.flush_interval:
            self.flush()
        return True

    def flush(self):
        with self._lock:
            self._flush_locked()

    def _flush_locked(self):
        if self.failed or (not self.pending and not self._status_dirty):
            return
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            if not self._status_restored:
                status_path = checked_path(self.directory, "status.json")
                if status_path.exists():
                    try:
                        previous = json.loads(status_path.read_bytes())
                        if previous["run_id"] != self.run_id:
                            raise ValueError("Status belongs to another run")
                        self.dropped += previous["dropped"]
                        self.losses.extend(previous["losses"])
                    except (ValueError, KeyError, TypeError):
                        self.losses.append(dict(reason="status_unavailable"))
                self._status_restored = True
            if self.segment is None:
                paths = self._segments()
                self.segment = int(paths[-1].stem.split("-")[1]) if paths else 0
                if paths:
                    with paths[-1].open("rb") as stream:
                        stream.seek(0, 2)
                        size = stream.tell()
                        if size:
                            stream.seek(-1, 2)
                            if stream.read(1) != b"\n":
                                self.losses.append(dict(segment=self.segment, reason="incomplete_tail", end=size))
                                self.segment += 1
            while self.pending:
                path = checked_path(self.directory, f"events-{self.segment:08d}.jsonl")
                size = path.stat().st_size if path.exists() else 0
                if size and size + len(self.pending[0]) > self.segment_bytes:
                    self.segment += 1
                    continue
                with path.open("ab") as stream:
                    while self.pending and (not size or size + len(self.pending[0]) <= self.segment_bytes):
                        payload = self.pending[0]
                        if stream.write(payload) != len(payload):
                            raise OSError("Incomplete observation write")
                        self.pending.popleft()
                        self.pending_bytes -= len(payload)
                        size += len(payload)
                    stream.flush()
                paths = self._segments()
                for expired in paths[: -self.retained_segments]:
                    expired.unlink()
                    self._identities = None
            status_path = checked_path(self.directory, "status.json")
            status_path.write_bytes(encode_json(dict(run_id=self.run_id, dropped=self.dropped, losses=self.losses)))
            self._status_dirty = False
            self.last_flush = time.monotonic()
        except (OSError, ValueError):
            self.failed = True
            self.dropped += len(self.pending)
            self.pending.clear()
            self.pending_bytes = 0
            raise

    def read_after(self, cursor=None, *, limit=100):
        with self._lock:
            cursor = cursor or ObservationCursor(self.run_id)
            cursor_error = "Invalid observation cursor or limit"
            if not isinstance(cursor, ObservationCursor) or cursor.run_id != self.run_id:
                raise ValueError(cursor_error)
            if cursor.stream != "observations" or type(limit) is not int or limit < 1:
                raise ValueError(cursor_error)
            if any(type(v) is not int or v < 0 for v in (cursor.segment, cursor.offset)):
                raise ValueError(cursor_error)
            paths = self._segments()
            if not paths:
                return [], cursor
            first = int(paths[0].stem.split("-")[1])
            if cursor.segment < first:
                raise ObservationGap(f"Observation segments before {first} expired")
            records, segment, offset = [], cursor.segment, cursor.offset
            for path in paths:
                path = checked_path(self.directory, path.name)
                number = int(path.stem.split("-")[1])
                if number < segment:
                    continue
                if number != segment:
                    segment, offset = number, 0
                with path.open("rb") as stream:
                    if offset > path.stat().st_size:
                        raise ObservationGap("Observation cursor exceeds stored bytes")
                    stream.seek(offset)
                    while len(records) < limit:
                        line = stream.readline()
                        if not line:
                            break
                        if not line.endswith(b"\n"):
                            raise ObservationGap(f"Incomplete observation tail: {number}:{stream.tell() - len(line)}")
                        try:
                            value = json.loads(line)
                        except ValueError as exc:
                            raise ObservationGap(f"Invalid observation bytes: {number}:{offset}") from exc
                        if value.get("run_id") != self.run_id:
                            raise ObservationGap("Observation belongs to another run")
                        records.append(value)
                        offset = stream.tell()
                    if len(records) == limit:
                        break
            return records, ObservationCursor(self.run_id, segment=segment, offset=offset)

    def status(self):
        with self._lock:
            return dict(
                queued=len(self.pending),
                queued_bytes=self.pending_bytes,
                dropped=self.dropped,
                failed=self.failed,
                losses=list(self.losses),
            )
