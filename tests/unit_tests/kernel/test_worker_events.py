# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real Worker transport independent of logging and result publication."""

import hashlib
import time
from pathlib import Path

import pytest

from corsi.kernel.dispatch.worker import ProcessExecutor
from corsi.kernel.dispatch.worker_events import collect_worker_events
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.run_events import RunEvents
from corsi.substrate.telemetry.observation_stream import ObservationStream


@pytest.mark.parametrize("mode", ["completed", "failed", "cancelled", "no_result"])
def test_worker_events_arrive_during_execution_and_all_end_paths(tmp_path, mode):
    events = RunEvents(Archive(tmp_path, "run"))
    executor = ProcessExecutor(tmp_path / "executions", events=events)
    context = dict(run_id="run", call_id="operator", execution_id="execution")
    cancel = False
    iterator = executor.iterate(
        "execution",
        dict(module=__name__, name="EventWorker"),
        "work",
        [str(tmp_path), mode],
        timeout=5,
        event_context=context,
        cancelled=lambda: cancel,
    )
    seen_live = False
    while True:
        try:
            next(iterator)
        except StopIteration as end:
            result = end.value
            break
        records = events.query_events(execution_id="execution")
        if any(e["kind"] == "worker_ready" for e in records):
            seen_live = True
            if mode == "completed":
                (tmp_path / "release").touch()
            elif mode == "cancelled":
                cancel = True
        time.sleep(0.01)
    assert result["status"] == ("completed" if mode == "completed" else "failed")
    if mode in ("completed", "cancelled"):
        assert seen_live
    if mode == "cancelled":
        assert result["cancelled"]
    directory = executor.directory / hashlib.sha256(b"execution").hexdigest()
    if mode in ("cancelled", "no_result"):
        assert not (directory / "result.json").exists()
    before = events.query_events(execution_id="execution")
    assert sum(e["kind"] == "worker_ready" for e in before) == 1
    assert all(all(e[k] == v for k, v in context.items()) for e in before)
    resumed = RunEvents(Archive(tmp_path, "run"))
    assert ProcessExecutor(executor.directory, events=resumed).recover("execution") == result
    assert resumed.query_events(execution_id="execution") == before
    assert not (tmp_path / "logs").exists()
    assert not (tmp_path / "observability/consumers").exists()


def source(tmp_path, event):
    directory = tmp_path / "worker"
    stream = ObservationStream(directory / "observability", "run", batch_size=1)
    stream.add(event)
    return directory


def test_transport_restart_after_destination_flush_before_position_save(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    import corsi.kernel.dispatch.worker_events as transport

    context = dict(run_id="run", call_id="call", execution_id="execution")
    event = dict(
        context,
        record_id="stable",
        kind="worker_ready",
        source="worker",
        schema_version=1,
        occurred_at=datetime.now(UTC).isoformat(),
    )
    directory = source(tmp_path, event)
    events = RunEvents(Archive(tmp_path / "run", "run"))
    publish = transport.durable_publish

    def crash(*args, **kwargs):
        raise OSError("Stopped before transport position publication")

    monkeypatch.setattr(transport, "durable_publish", crash)
    collect_worker_events(events, directory, context)
    before = events.query_events()
    assert len(before) == 1
    assert not list((events.archive.directory / "observability/imports").glob("*.json"))
    monkeypatch.setattr(transport, "durable_publish", publish)
    restarted = RunEvents(Archive(events.archive.directory, "run"))
    collect_worker_events(restarted, directory, context)
    collect_worker_events(restarted, directory, context)
    assert restarted.query_events() == before
    assert len(list((events.archive.directory / "observability/imports").glob("*.json"))) == 1


def test_worker_cannot_forge_identity_or_submit_formal_fact(tmp_path):
    context = dict(run_id="run", call_id="call", execution_id="authorized-execution")
    events = RunEvents(Archive(tmp_path / "run", "run"))
    for idx, change in enumerate((dict(execution_id="forged"), dict(kind="stage_result"))):
        event = dict(context, record_id=f"forged-{idx}", kind="worker_ready")
        event.update(change)
        directory = source(tmp_path / f"src-{idx}", event)
        with pytest.raises(ValueError, match="authorized-execution"):
            collect_worker_events(events, directory, context)
    assert events.archive.history() == []
    assert events.query_events() == []


def test_observation_replay_rejects_same_identity_different_payload(tmp_path):
    events = RunEvents(Archive(tmp_path, "run"))
    event = dict(record_id="stable", kind="worker_ready", execution_id="execution")
    events.append_observation(event)
    events.flush()
    restarted = RunEvents(Archive(tmp_path, "run"))
    # Preserve occurred time from the saved record when simulating source replay.
    saved = restarted.query_events()[0]
    assert restarted.append_observation(saved)
    with pytest.raises(ValueError, match="execution: stable"):
        restarted.append_observation(dict(saved, message="changed"))


def test_failed_destination_does_not_acknowledge_a_buffered_identity(tmp_path, monkeypatch):
    context = dict(run_id="run", call_id="call", execution_id="execution")
    directory = source(tmp_path, dict(context, record_id="stable", kind="worker_ready"))
    events = RunEvents(Archive(tmp_path / "run", "run"))

    def fail():
        events.observations.failed = True
        events.observations.pending.clear()
        events.observations.pending_bytes = 0
        raise OSError("Destination write failed")

    monkeypatch.setattr(events, "flush", fail)
    collect_worker_events(events, directory, context)
    collect_worker_events(events, directory, context)
    assert not list((events.archive.directory / "observability/imports").glob("*.json"))
    assert events.query_events() == []
    restarted = RunEvents(Archive(events.archive.directory, "run"))
    collect_worker_events(restarted, directory, context)
    assert len(restarted.query_events()) == 1


class EventWorker:
    def work(self, directory, mode):
        import os

        from corsi.substrate.telemetry.runtime_logging import emit

        directory = Path(directory)
        emit("worker_ready", message="visible before result")
        if mode == "no_result":
            os._exit(31)
        if mode == "failed":
            raise RuntimeError("Expected worker failure")
        until = time.monotonic() + 10
        while not (directory / "release").exists():
            if time.monotonic() > until:
                raise TimeoutError("Parent did not observe Worker event")
            time.sleep(0.01)
        return "done"
