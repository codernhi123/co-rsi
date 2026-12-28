# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Committed event identity, legacy queries and Journal recovery boundaries."""

import json
import sys
from contextvars import Context
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from corsi.kernel.state.journal import Journal
from corsi.substrate.storage.archive import Archive, EventValidationError, RecordConflict
from corsi.substrate.storage.run_events import EventCursor, RunEvents, event_context, event_scope


def test_event_context_isolated_across_scopes_and_execution_contexts(tmp_path):
    service = RunEvents(Archive(tmp_path, "run"))
    outer = {"call_id": "outer"}
    first, second = Context(), Context()

    def run_first():
        with event_scope(service, outer):
            outer["call_id"] = "changed outside the scope"
            assert event_context.get() == {"call_id": "outer"}
            def _raise_in_nested_scope():
                with event_scope(service):
                    event_context.get()["call_id"] = "inner"
                    assert second.run(event_context.get) == {}
                    raise RuntimeError("nested failure")

            with pytest.raises(RuntimeError, match="nested failure"):
                _raise_in_nested_scope()
            assert event_context.get() == {"call_id": "outer"}

    first.run(run_first)
    assert first.run(event_context.get) == second.run(event_context.get) == {}
    with pytest.raises(TypeError):
        first.run(event_context.get)["call_id"] = "leak"
    assert second.run(event_context.get) == {}


def fact(key="start"):
    return dict(
        record_id=key,
        run_id="run",
        kind="attempt_started",
        attempt_id=key,
        occurred_at=datetime.now(UTC).isoformat(),
    )


def test_commit_retry_keeps_observation_and_conflicts(tmp_path):
    archive = Archive(tmp_path, "run")
    events = RunEvents(archive)
    event = fact()
    first = events.append_fact(event)
    assert first["event"]["schema_version"] == 1
    assert first["event"]["source"] == "corsi"
    assert datetime.fromisoformat(first["event"]["observed_at"]).utcoffset() is not None
    assert RunEvents(Archive(tmp_path, "run")).append_fact(event) == first
    with pytest.raises(RecordConflict):
        events.append_fact(dict(event, attempt_id="other"))
    assert len(tmp_path.joinpath("archive.jsonl").read_text().splitlines()) == 1


def test_legacy_page_does_not_rewrite_facts_or_share_mutable_state(tmp_path):
    archive = Archive(tmp_path, "run")
    old = fact()
    archive.append(old)
    before = archive.path.read_bytes()
    events = RunEvents(archive)
    records, cursor = events.read_events(limit=1)
    assert records[0]["event"]["record_id"] == old["record_id"]
    assert records[0]["event"]["source"] == "legacy"
    assert records[0]["event"]["observed_at"] == old["occurred_at"]
    records[0]["event"]["attempt_id"] = "changed"
    assert archive.get("start")["event"] == old
    assert events.read_events(cursor) == ([], cursor)
    assert events.append_fact(old)["event"] == old
    assert archive.path.read_bytes() == before


def test_pages_resume_from_persisted_cursor_without_history_copy(tmp_path, monkeypatch):
    archive = Archive(tmp_path, "run")
    events = RunEvents(archive)
    for i in range(5):
        events.append_fact(fact(str(i)))

    def no_history():
        raise AssertionError("Paged consumption must not copy whole history")

    monkeypatch.setattr(archive, "history", no_history)
    page, cursor = events.read_events(limit=2)
    saved = json.loads(json.dumps(vars(cursor)))
    recovered = RunEvents(Archive(tmp_path, "run"))
    tail, end = recovered.read_events(EventCursor(**saved), limit=10)
    assert [r["event"]["record_id"] for r in page + tail] == [str(i) for i in range(5)]
    replay, _ = recovered.read_events(EventCursor(**saved), limit=10)
    # Independent set projection stays stable if processing succeeds before cursor saving.
    assert len({r["event"]["record_id"] for r in page + tail + replay}) == 5
    assert end.sequence == 5


@pytest.mark.parametrize(
    "cursor",
    [
        EventCursor("other"),
        EventCursor("run", "telemetry"),
        EventCursor("run", sequence=-1),
        EventCursor("run", sequence=True),
    ],
)
def test_invalid_cursor(tmp_path, cursor):
    service = RunEvents(Archive(tmp_path, "run"))
    with pytest.raises((ValueError, EventValidationError)):
        service.read_events(cursor)


@pytest.mark.parametrize("limit", [0, -1, True, 1.5])
def test_invalid_page_limit(tmp_path, limit):
    service = RunEvents(Archive(tmp_path, "run"))
    with pytest.raises(EventValidationError):
        service.read_events(limit=limit)


@pytest.mark.parametrize(
    "fields",
    [
        dict(schema_version=True),
        dict(schema_version=2),
        dict(source=""),
        dict(observed_at="2026-11-17T00:00:00"),
        dict(call_id=""),
    ],
)
def test_invalid_envelope(tmp_path, fields):
    service = RunEvents(Archive(tmp_path, "run"))
    with pytest.raises(EventValidationError):
        service.append_fact(dict(fact(), **fields))


def test_journal_frozen_event_recovers_after_commit_failure(tmp_path, monkeypatch):
    archive = Archive(tmp_path, "run")
    journal = Journal(archive)
    append = archive.append

    def fail_final(event):
        if event["record_id"] == "start":
            raise OSError("Injected final commit failure")
        return append(event)

    monkeypatch.setattr(archive, "append", fail_final)
    with pytest.raises(OSError):
        journal.event("start", "attempt_started", attempt_id="attempt")
    assert archive.get("start") is None
    recovered = Journal(Archive(tmp_path, "run"))
    result = recovered.event("start", "attempt_started", attempt_id="attempt")
    assert result["event"]["attempt_id"] == "attempt"
    assert recovered.event("start", "attempt_started", attempt_id="attempt") == result
    rows = [json.loads(line) for line in archive.path.read_text().splitlines()]
    assert sum(r["event"]["record_id"] == "start" for r in rows) == 1


def test_formal_append_is_independent_of_logging_and_statistics(tmp_path, monkeypatch):
    from corsi.substrate.metering.llm_meter import UsageMeter

    archive = Archive(tmp_path, "run")
    events = RunEvents(archive)

    def forbidden(*args, **kwargs):
        raise AssertionError("Saving facts must not compute usage")

    monkeypatch.setattr(UsageMeter, "__init__", forbidden)
    first = events.append_fact(fact())
    fact_event = first["event"]
    assert events.append_fact(fact_event) == first
    assert events.query_events() == [fact_event]
    assert not (tmp_path / "observability").exists()
    assert not hasattr(events, "consume")


def test_run_recorders_reuse_the_owned_service(tmp_path):
    from corsi.substrate.metering.llm_meter import UsageRecorder
    from corsi.substrate.storage.run_events import for_archive

    archive = Archive(tmp_path, "run")
    events = RunEvents(archive)
    assert Journal(archive).events is events
    assert for_archive(UsageRecorder(archive).archive) is events
    events.close()
    with pytest.raises(RuntimeError, match="closed"):
        events.append_fact(fact())


def test_worker_context_validation_and_redaction(tmp_path):
    events = RunEvents(Archive(tmp_path, "run"), secrets=("secret-value",))
    context = dict(run_id="run", execution_id="execution", call_id="call")
    assert events.append_observation(
        dict(kind="model_call_started", message="secret-value", password="secret-value", **context)
    )
    events.flush()
    from corsi.substrate.telemetry.observation_stream import ObservationCursor

    page, cursor = events.read_events(ObservationCursor("run"))
    assert len(page) == 1 and page[0]["execution_id"] == "execution"
    assert cursor.offset > 0
    payload = b"".join(p.read_bytes() for p in (tmp_path / "observability").glob("events-*.jsonl"))
    assert b"secret-value" not in payload
    assert b"REDACTED" in payload
    with pytest.raises(ValueError, match="require append_fact"):
        events.append_observation(dict(kind="stage_result"))
    assert events.archive.operator_history() == []


def test_segment_rotation_tail_gap_and_queue_bounds(tmp_path):
    from corsi.substrate.telemetry.observation_stream import (
        ObservationCursor,
        ObservationGap,
        ObservationStream,
    )

    stream = ObservationStream(tmp_path, "run", batch_size=1, segment_bytes=80, retained_segments=2)
    for i in range(5):
        stream.add(dict(run_id="run", record_id=str(i), message="x" * 50))
    assert len(list(tmp_path.glob("events-*.jsonl"))) == 2
    with pytest.raises(ObservationGap, match="expired"):
        stream.read_after(ObservationCursor("run"))
    latest = sorted(tmp_path.glob("events-*.jsonl"))[-1]
    with latest.open("ab") as f:
        f.write(b'{"partial":')
    restarted = ObservationStream(tmp_path, "run", batch_size=1)
    restarted.add(dict(run_id="run", message="after restart"))
    assert restarted.status()["losses"][0]["reason"] == "incomplete_tail"
    bounded = ObservationStream(tmp_path / "small", "run", queue_bytes=20)
    assert not bounded.add(dict(run_id="run", message="too large"))
    assert bounded.status()["queued_bytes"] <= 20
    assert bounded.status()["dropped"] == 1
    # Formal facts remain readable despite lost telemetry.
    archive = Archive(tmp_path / "formal", "run")
    RunEvents(archive).append_fact(fact())
    assert len(archive.history()) == 1


def test_real_exit_after_fact_commit_preserves_read_identity(tmp_path):
    import os
    import subprocess

    program = """
import os,sys
from pathlib import Path
from datetime import UTC,datetime
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.run_events import RunEvents
service=RunEvents(Archive(Path(sys.argv[1]), "run"))
service.append_fact(dict(
    record_id="start", run_id="run", kind="attempt_started", attempt_id="start",
    occurred_at=datetime.now(UTC).isoformat()
))
os._exit(81)
"""
    result = subprocess.run(
        [sys.executable, "-c", program, str(tmp_path)],
        env=dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path)),
        timeout=10,
    )
    assert result.returncode == 81
    service = RunEvents(Archive(tmp_path, "run"))
    first = service.read_events()[0]
    assert first == service.read_events()[0]
    assert first[0]["event"]["record_id"] == "start"


def test_basic_management_read_does_not_expand_training_history(tmp_path):
    archive = Archive(tmp_path, "run")
    events = RunEvents(archive)
    events.append_fact(fact())
    Journal(archive).put("private-context", dict(secret="test-context"))
    events.append_observation(dict(kind="model_trace_recorded", purpose="test", message="hidden"))
    events.flush()
    assert any(e["kind"] == "model_trace_recorded" for e in events.query_events())
    exported = archive.operator_history()
    assert [r["event"]["kind"] for r in exported] == ["attempt_started"]
    assert "test-context" not in json.dumps(exported)


def test_observation_failure_keeps_formal_commit_and_runtime_log(tmp_path, monkeypatch):
    from corsi.substrate.telemetry.observation_stream import ObservationStream
    from corsi.substrate.telemetry.runtime_logging import emit, run_log_scope

    def fail(self):
        raise OSError("Observation disk unavailable")

    def unavailable(_message):
        raise OSError("Fallback stderr unavailable")

    monkeypatch.setattr(ObservationStream, "flush", fail)
    monkeypatch.setattr(sys, "__stderr__", SimpleNamespace(write=unavailable))
    archive = Archive(tmp_path, "run")

    with event_scope(RunEvents(archive)), run_log_scope(tmp_path, "run"):
        emit("execution_started")
        Journal(archive).event("start", "attempt_started", attempt_id="start")
    assert archive.get("start")["event"]["kind"] == "attempt_started"
    lines = [json.loads(line) for line in (tmp_path / "logs/runtime.log").read_text().splitlines()]
    assert any(line["event"] == "execution_started" for line in lines)


def test_event_load_keeps_queue_bounded_and_formal_facts_complete(tmp_path):
    import statistics
    import time
    import tracemalloc

    service = RunEvents(Archive(tmp_path, "run"))
    latencies = []
    peak_queue = 0
    tracemalloc.start()
    started = time.monotonic()
    for index in range(10000):
        service.append_observation(
            dict(
                kind="model_stream_chunk",
                call_id="call",
                execution_id="execution",
                chunk_index=index,
            )
        )
        peak_queue = max(peak_queue, service.observations.pending_bytes)
        if index % 100 == 0:
            tick = time.perf_counter()
            service.append_fact(fact(str(index)))
            latencies.append(1000 * (time.perf_counter() - tick))
    service.flush()
    _, peak_memory = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert len(service.archive.history()) == 100
    assert peak_queue <= service.observations.queue_bytes
    assert service.observations.status()["dropped"] == 0
    sys.stdout.write(  # noqa: TID251 -- JSON load metrics
        json.dumps(
            dict(
                events=10000,
                formal_facts=100,
                elapsed_seconds=time.monotonic() - started,
                commit_median_ms=statistics.median(latencies),
                commit_p95_ms=sorted(latencies)[94],
                commit_max_ms=max(latencies),
                peak_queue_bytes=peak_queue,
                peak_memory_bytes=peak_memory,
                status=service.observations.status(),
            )
        )
        + "\n"
    )


def test_orphan_artifact_reconciliation_is_a_single_formal_recovery_fact(tmp_path):
    import hashlib

    archive = Archive(tmp_path / "plain", "run")
    key = "orphan"
    path = "runtime/" + hashlib.sha256(key.encode()).hexdigest() + ".json"
    archive.write_json_artifact(path, dict(value=123))
    journal = Journal(archive)
    assert journal.get(key) == dict(value=123)
    assert journal.get(key) == dict(value=123)
    records = archive.query(kind="recovery_recorded")
    assert len(records) == 1 and records[0]["event"]["action"] == "reconciled"
    assert records[0]["event"]["metadata"]["key"] == key

    retry_archive = Archive(tmp_path / "retry", "run")
    retry_key = "attempt-0:diagnose:recovery:0"
    retry_path = "runtime/" + hashlib.sha256(retry_key.encode()).hexdigest() + ".json"
    retry_archive.write_json_artifact(retry_path, dict(previous_execution_id="previous", next_ordinal=1))
    Journal(retry_archive).get(retry_key)
    assert len(retry_archive.query(kind="recovery_recorded")) == 1
    assert Journal(retry_archive).get(retry_key)["next_ordinal"] == 1


def test_non_usage_append_preserves_existing_meter_facts(tmp_path, monkeypatch):
    from corsi.substrate.metering.llm_meter import CallContext, UsageMeter, UsageRecorder

    archive = Archive(tmp_path, "run")
    recorder = UsageRecorder(archive)
    meter = UsageMeter("run", recorder)
    meter.record(
        "model",
        CallContext(run_id="run", purpose="worker_usage", stage="diagnose"),
        dict(input_tokens=1, output_tokens=1),
        provider="test",
        model="test",
    )
    before = recorder.facts()

    def forbidden(*args, **kwargs):
        raise AssertionError("Appending must not aggregate usage")

    monkeypatch.setattr(UsageMeter, "__init__", forbidden)
    archive.events.append_fact(fact("later"))
    assert recorder.facts() == before
    assert meter.summary()["known_tokens"] == 2
    assert not (tmp_path / "observability/consumers").exists()


def test_archive_write_failure_uses_independent_stderr(tmp_path, monkeypatch, capsys):
    import corsi.substrate.telemetry.runtime_logging as logging
    from corsi.substrate.storage.archive import ArchiveError, ArchivePaused

    archive = Archive(tmp_path, "run")
    archive.history()

    def read_failure():
        raise OSError("Disk unavailable")

    def recursive_event(*args, **kwargs):
        raise AssertionError("Archive failure must not use the event path")

    monkeypatch.setattr(archive, "_read", read_failure)
    monkeypatch.setattr(logging, "emit", recursive_event)
    monkeypatch.setattr(sys, "__stderr__", sys.stderr)
    with pytest.raises(ArchiveError, match="not confirmed durable"):
        archive.append(fact())
    assert "formal archive write unavailable" in capsys.readouterr().err
    with pytest.raises(ArchivePaused):
        archive.history()


def test_filtered_pages_advance_by_storage_position(tmp_path):
    from corsi.substrate.telemetry.observation_stream import ObservationCursor

    events = RunEvents(Archive(tmp_path, "run"))
    events.append_fact(dict(fact("a"), call_id="other"))
    events.append_fact(dict(fact("b"), call_id="wanted"))
    page, cursor = events.read_events(limit=1, call_id="wanted")
    assert page == [] and cursor.sequence == 1
    page, end = events.read_events(cursor, limit=1, call_id="wanted")
    assert page[0]["event"]["record_id"] == "b" and end.sequence == 2
    events.append_observation(dict(kind="progress", call_id="other"))
    events.append_observation(dict(kind="progress", call_id="wanted", execution_id="worker"))
    events.flush()
    page, cursor = events.read_events(ObservationCursor("run"), limit=1, call_id="wanted")
    assert not page and cursor.offset > 0
    page, end = events.read_events(cursor, limit=1, execution_id="worker")
    assert len(page) == 1 and end.offset > cursor.offset
