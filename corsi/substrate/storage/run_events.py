# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Coordinator-owned committed event entry and bounded management queries.

Archive remains the sole fact writer. This service never calls diagnostics from
inside an append and never projects management records into operator history.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import wraps
from types import MappingProxyType

from corsi.contracts.records import ArchiveEvent, ArchiveRecord


@dataclass(frozen=True)
class EventCursor:
    run_id: str
    stream: str = "archive"
    sequence: int = 0


class RunEvents:
    def __init__(self, archive, *, observation_options=None, secrets=()):
        from corsi.substrate.telemetry.observation_stream import ObservationStream

        self.archive = archive
        self.closed = False
        archive.events = self
        from corsi.substrate.telemetry.log_redaction import secrets_from

        self.secrets = secrets or secrets_from()
        self.observations = ObservationStream(
            archive.directory / "observability", archive.run_id, **(observation_options or {})
        )

    def append_fact(self, event: ArchiveEvent) -> ArchiveRecord:
        """Submit a fixed fact; retries keep the first observation timestamp."""
        self._check_open()
        value = dict(event)
        existing = self.archive.get(value.get("record_id"))
        # Preserve byte-compatible retries of old frozen Journal events too.
        if existing is not None:
            original = existing["event"]
            for key in ("schema_version", "source", "observed_at"):
                if key in original:
                    value.setdefault(key, original[key])
            result = self.archive.append(value)
            return result
        value.setdefault("schema_version", 1)
        value.setdefault("source", "corsi")
        value.setdefault("observed_at", datetime.now(UTC).isoformat())
        result = self.archive.append(value)
        return result

    def read_events(
        self,
        cursor: EventCursor | None = None,
        *,
        limit: int = 100,
        call_id=None,
        execution_id=None,
    ):
        """Return a management page and its exclusive, run-bound cursor.

        Legacy fields are adapted in the returned view only. The legacy
        observed time is an occurred-time fallback, not a recovered receipt.
        """
        from corsi.substrate.telemetry.observation_stream import ObservationCursor

        if isinstance(cursor, ObservationCursor):
            records, end = self.observations.read_after(cursor, limit=limit)
            return _filter(records, call_id, execution_id), end
        if cursor is None:
            cursor = EventCursor(self.archive.run_id)
        if not isinstance(cursor, EventCursor) or cursor.run_id != self.archive.run_id or cursor.stream != "archive":
            raise ValueError("Cursor belongs to a different run or stream")
        records = self.archive.read_after(cursor.sequence, limit=limit)
        for record in records:
            event = record["event"]
            event.setdefault("schema_version", 1)
            event.setdefault("source", "legacy")
            event.setdefault("observed_at", event["occurred_at"])
        sequence = records[-1]["sequence"] if records else cursor.sequence
        return [r for r in records if _matches(r["event"], call_id, execution_id)], EventCursor(
            self.archive.run_id, sequence=sequence
        )

    def append_observation(self, event):
        """Accept only telemetry. Formal event kinds require append_fact."""
        import uuid

        from corsi.substrate.storage._archive_storage import redact
        from corsi.substrate.storage.archive import _FIELDS
        from corsi.substrate.telemetry.log_redaction import redact_text

        self._check_open()
        value = dict(event)
        if not isinstance(value.get("kind"), str) or not value["kind"].strip():
            raise ValueError("Observation kind must be nonempty")
        if value.get("kind") in _FIELDS:
            raise ValueError("Formal facts require append_fact")
        if value.get("run_id", self.archive.run_id) != self.archive.run_id:
            raise ValueError("Observation belongs to another run")
        now = datetime.now(UTC).isoformat()
        value.setdefault("record_id", uuid.uuid4().hex)
        value.setdefault("occurred_at", now)
        value.setdefault("observed_at", now)
        value.setdefault("schema_version", 1)
        value.setdefault("source", "corsi")
        value["run_id"] = self.archive.run_id
        if type(value["schema_version"]) is not int or value["schema_version"] != 1:
            raise ValueError("Unsupported observation schema_version")
        for key in (
            "record_id",
            "source",
            "attempt_id",
            "call_id",
            "execution_id",
            "trace_id",
            "span_id",
            "parent_span_id",
        ):
            if key in value and (not isinstance(value[key], str) or not value[key].strip()):
                raise ValueError(f"Invalid observation {key}")
        for key in ("occurred_at", "observed_at"):
            if not isinstance(value[key], str):
                raise ValueError(f"Invalid observation {key}")
            timestamp = datetime.fromisoformat(value[key])
            if timestamp.utcoffset() is None:
                raise ValueError(f"Observation {key} requires timezone")
        import json

        from corsi.substrate.storage._archive_storage import encode_json

        value = json.loads(redact_text(encode_json(redact(value, self.secrets)).decode(), self.secrets))
        accepted = self.observations.add(value)
        if value.get("kind", "").endswith("_started"):
            self.observations.flush()
        return accepted

    def _check_open(self):
        if self.closed:
            raise RuntimeError("Run event storage is closed")

    def flush(self):
        self.observations.flush()

    def close(self):
        if not self.closed:
            try:
                self.flush()
            except Exception:
                emergency()
            self.closed = True

    def query_events(self, *, call_id=None, execution_id=None):
        """Read stored events filtered by their authorized run identities."""

        def matches(event):
            if call_id is not None and event.get("call_id") != call_id:
                return False
            return execution_id is None or event.get("execution_id") == execution_id

        result, cursor = [], None
        while True:
            records, cursor = self.read_events(cursor, limit=100)
            for record in records:
                event = record["event"]
                if matches(event):
                    result.append(event)
            if not records:
                break
        from corsi.substrate.telemetry.observation_stream import ObservationCursor

        cursor = ObservationCursor(self.archive.run_id)
        while True:
            records, cursor = self.observations.read_after(cursor)
            result.extend(event for event in records if matches(event))
            if not records:
                break
        result = list({event["record_id"]: event for event in reversed(result)}.values())
        return sorted(result, key=lambda e: (e["occurred_at"], e.get("observed_at", e["occurred_at"])))


def _matches(event, call_id, execution_id):
    return (call_id is None or event.get("call_id") == call_id) and (
        execution_id is None or event.get("execution_id") == execution_id
    )


def _filter(events, call_id, execution_id):
    return [event for event in events if _matches(event, call_id, execution_id)]


def for_archive(archive):
    """Reuse the run-owned service, including standalone recorder usage."""
    service = getattr(archive, "events", None)
    return service if service is not None else RunEvents(archive)


_current_events = ContextVar("corsi_run_events", default=None)
event_context = ContextVar("corsi_event_context", default=MappingProxyType({}))


@contextmanager
def event_scope(events, context=None):
    # Inherit identifiers while keeping scope-local writes out of the parent.
    local_context = dict(event_context.get() if context is None else context)
    service_token = _current_events.set(events)
    context_token = event_context.set(local_context)
    try:
        yield events
    finally:
        try:
            try:
                events.flush()
            except Exception:
                emergency()
        finally:
            event_context.reset(context_token)
            _current_events.reset(service_token)


def event_operation(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        owner = getattr(self, "_kernel", self)
        with event_scope(owner.events):
            return method(self, *args, **kwargs)

    return wrapped


def emergency(message="corsi: observation sink unavailable; formal facts remain independent\n"):
    """Try the independent stderr sink once without re-entering diagnostics."""
    import sys

    try:
        return sys.__stderr__.write(message) == len(message)
    except Exception:
        return False


def append_current(kind, **fields):
    service = _current_events.get()
    if service is not None:
        try:
            value = dict(kind=kind, **fields)
            value.update(event_context.get())
            # Optional correlation fields are absent when no attempt owns a call.
            for field in ("attempt_id", "call_id", "execution_id", "trace_id", "span_id", "parent_span_id"):
                if field in value and value[field] is None:
                    del value[field]
            service.append_observation(value)
        except Exception:
            emergency()


def flush_observations():
    import time

    service = _current_events.get()
    if (
        service is not None
        and time.monotonic() - service.observations.last_flush >= service.observations.flush_interval
    ):
        try:
            service.flush()
        except Exception:
            emergency()
