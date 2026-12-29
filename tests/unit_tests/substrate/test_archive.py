# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""S_04 factual history, persistence failures and explicit repair acceptance."""

import base64
import json
import os
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest

from corsi.contracts.models import FileState
from corsi.substrate.storage import _archive_storage as storage
from corsi.substrate.storage.archive import (
    Archive,
    ArchiveCorruption,
    ArchiveError,
    ArchivePaused,
    EventValidationError,
    RecordConflict,
)
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("failures", [0, 2, 5, 6])
def test_atomic_replace_retries_reader_conflicts(tmp_path, monkeypatch, failures):
    path = tmp_path / "report.json"
    path.write_bytes(b"old")
    original = storage._replace_once
    attempts = []
    delays = []

    def replace(source, destination):
        attempts.append(source)
        assert destination.read_bytes() == b"old"
        if len(attempts) <= failures:
            raise PermissionError("busy")
        original(source, destination)

    monkeypatch.setattr(storage, "_replace_once", replace)
    monkeypatch.setattr(storage.time, "sleep", delays.append)
    if failures == 6:
        with pytest.raises(PermissionError, match="busy"):
            storage.durable_publish(path, b"new", replace=True)
        assert path.read_bytes() == b"old"
    else:
        storage.durable_publish(path, b"new", replace=True)
        assert path.read_bytes() == b"new"
    assert len(attempts) == min(failures + 1, 6)
    assert len(set(attempts)) == 1
    assert len(delays) == len(attempts) - 1
    assert sum(delays) < 1
    assert not list(tmp_path.glob(".archive-*"))


def test_atomic_replace_other_errors_are_immediate(tmp_path, monkeypatch):
    def fail(source, destination):
        raise OSError("disk error")

    monkeypatch.setattr(storage, "_replace_once", fail)
    monkeypatch.setattr(storage.time, "sleep", lambda delay: pytest.fail("unexpected retry"))
    with pytest.raises(OSError, match="disk error"):
        storage.durable_publish(tmp_path / "report.json", b"new", replace=True)
    assert not list(tmp_path.iterdir())


def event(kind, record_id, **fields):
    return {
        "run_id": "run",
        "record_id": record_id,
        "kind": kind,
        "occurred_at": "2026-11-04T10:00:00+08:00",
        **fields,
    }


@pytest.fixture
def snapshots(tmp_path):
    return SnapshotStore(tmp_path / "run", FileRules(lambda path: True, "all"))


@pytest.fixture
def ledger(tmp_path, snapshots):
    return Archive(tmp_path / "run", "run", snapshots={"run": snapshots})


@pytest.fixture
def parent(snapshots):
    snapshot = snapshots.save(build_snapshot({"operator.py": FileState(b"original")}))
    return {"run_id": "run", "snapshot_id": snapshot.snapshot_id}


@pytest.fixture
def candidate(snapshots, parent):
    snapshot = snapshots.save(
        build_snapshot({"operator.py": FileState(b"improved")}, parent=snapshots.load(parent["snapshot_id"]))
    )
    return {"run_id": "run", "snapshot_id": snapshot.snapshot_id}


def start(ledger, attempt_id="attempt"):
    return ledger.append(event("attempt_started", f"start-{attempt_id}", attempt_id=attempt_id))


@pytest.mark.parametrize(
    "action",
    [
        lambda archive: archive.write_artifact("new.txt", b"x"),
        lambda archive: archive.append(event("attempt_started", "another-start", attempt_id="another")),
        lambda archive: archive.repair_tail(),
    ],
)
def test_readonly_archive_rejects_mutations(ledger, action):
    start(ledger)
    directory = ledger.directory
    before = {path.relative_to(directory): path.read_bytes() for path in directory.rglob("*") if path.is_file()}

    archive = Archive(directory, "run", read_only=True)
    with pytest.raises(ArchiveError, match="read-only"):
        action(archive)

    after = {path.relative_to(directory): path.read_bytes() for path in directory.rglob("*") if path.is_file()}
    assert after == before


def evaluate(ledger, reference, evaluation_id, *, purpose="val", **fields):
    artifact = ledger.write_json_artifact(
        f"results/{evaluation_id}.json", {"task_results": [{"task_id": "t", "score": 1}]}
    )
    return ledger.append(
        event(
            "evaluation_recorded",
            f"eval-{evaluation_id}",
            evaluation_id=evaluation_id,
            snapshot=reference,
            purpose=purpose,
            conditions={
                "split": "train" if purpose == "probe" else purpose,
                "task_ids": ["t"],
                "task_set_id": "set-v1",
                "grader_id": "grader-v1",
                "runtime_id": "runtime-v1",
            },
            artifacts=[artifact],
            **fields,
        )
    )


def promotion(ledger, parent, candidate):
    start(ledger)
    evaluate(ledger, parent, "parent-val")
    evaluate(ledger, candidate, "candidate-val")
    return event(
        "attempt_finished",
        "promote",
        attempt_id="attempt",
        status="promoted",
        reason="Gate accepted",
        stage="gate",
        parent=parent,
        candidate=candidate,
        evaluation_refs=[
            {"run_id": "run", "evaluation_id": "parent-val"},
            {"run_id": "run", "evaluation_id": "candidate-val"},
        ],
    )


def test_select_failure_preserves_partial_facts_and_missing_associations(tmp_path):
    for idx, failure_kind in enumerate(("operator", "infrastructure")):
        ledger = Archive(tmp_path / failure_kind, "run", snapshots={})
        start(ledger)
        ledger.append(
            event(
                "stage_result",
                f"select-failed-{idx}",
                attempt_id="attempt",
                stage="select",
                status="failed",
                reason="selection failed",
                failure_kind=failure_kind,
                usage={"worker_tokens": None, "target_tokens": 0},
            )
        )
        final = ledger.append(
            event(
                "attempt_finished",
                f"failed-{idx}",
                attempt_id="attempt",
                stage="select",
                status="failed",
                reason="selection failed",
                failure_kind=failure_kind,
            )
        )
        assert len(ledger.history()) == 3
        assert ledger.attempt("attempt")["terminal"] == final
        assert "parent" not in final["event"] and "candidate" not in final["event"]
        usage = ledger.get(f"select-failed-{idx}")["event"]["usage"]
        assert usage == {"worker_tokens": None, "target_tokens": 0}
        assert ledger.accepted_versions() == []


def test_stage_facts_are_available_before_the_attempt_finishes(ledger, parent, candidate):
    start(ledger)
    for stage in ("select", "rollout", "diagnose", "optimize", "filter", "gate"):  # test-lint: allow-loop (appends sequential stages before verifying aggregate count)
        ledger.append(
            event(
                "stage_result",
                f"stage-{stage}",
                attempt_id="attempt",
                stage=stage,
                status="completed",
                parent=parent,
            )
        )
        assert ledger.query(stage=stage)[0]["event"]["attempt_id"] == "attempt"
    assert len(ledger.attempt("attempt")["records"]) == 7
    assert ledger.attempt("attempt")["terminal"] is None
    assert ledger.attempt("unknown") == {"records": [], "terminal": None}


def test_no_change_and_strategy_rejections_are_not_failures(ledger, parent, candidate):
    for status in ("no_change", "rejected_filter", "rejected_gate"):
        start(ledger, status)
        fields = {"parent": parent}
        if status != "no_change":
            fields["candidate"] = candidate
        ledger.append(
            event(
                "attempt_finished",
                status,
                attempt_id=status,
                status=status,
                reason="policy result",
                **fields,
            )
        )
    assert ledger.query(status="failed") == []
    assert len(ledger.query(kind="attempt_finished")) == 3
    assert ledger.accepted_versions() == []


def test_idempotency_ignores_object_key_order_but_not_changed_content(ledger):
    request = event("attempt_started", "start", attempt_id="a", metadata={"b": 2, "a": 1})
    first = ledger.append(request)
    reversed_event = dict(reversed(list(request.items())))
    reversed_event["metadata"] = {"a": 1, "b": 2}
    assert ledger.append(reversed_event) == first
    assert len(ledger.history()) == 1
    with pytest.raises(RecordConflict):
        ledger.append({**request, "occurred_at": "2026-11-04T11:00:00+08:00"})
    with pytest.raises(RecordConflict):
        ledger.append({**request, "metadata": {"b": 2, "a": True}})
    assert len(ledger.path.read_bytes().splitlines()) == 1
    second = start(ledger, "next")
    assert second["sequence"] == first["sequence"] + 1


def test_returned_and_submitted_objects_do_not_alias_archive_state(ledger):
    request = event("attempt_started", "start", attempt_id="a", metadata={"nested": [1]})
    saved = ledger.append(request)
    request["metadata"]["nested"].append(2)
    saved["event"]["metadata"]["nested"].append(3)
    history = ledger.history()
    history[0]["event"]["metadata"]["nested"].append(4)
    assert ledger.get("start")["event"]["metadata"] == {"nested": [1]}


def test_same_snapshot_multiple_evaluations_remain_independent(ledger, parent):
    first = evaluate(ledger, parent, "first")
    second = evaluate(ledger, parent, "second")
    assert first["event"]["conditions"] == second["event"]["conditions"]
    assert [record["event"]["evaluation_id"] for record in ledger.query(snapshot=parent, purpose="val")] == [
        "first",
        "second",
    ]
    with pytest.raises(EventValidationError, match="evaluation_id"):
        ledger.append({**first["event"], "record_id": "duplicate-evaluation"})
    assert len(ledger.history()) == 2


def test_promotion_is_reconstructed_only_from_durable_acceptance(ledger, parent, candidate, snapshots):
    terminal = promotion(ledger, parent, candidate)
    assert ledger.accepted_versions() == []
    accepted = ledger.append(terminal)
    reopened = Archive(ledger.directory, "run", snapshots={"run": snapshots})
    assert reopened.get("promote") == accepted
    assert reopened.accepted_versions() == [candidate]
    assert reopened.attempt("attempt")["terminal"] == accepted
    assert not (ledger.directory / "current.json").exists()
    assert reopened.append(terminal) == accepted


def test_snapshot_facts_and_cross_run_references(ledger, parent, snapshots, tmp_path):
    ledger.append(event("snapshot_recorded", "snapshot", snapshot=parent))
    external = Archive(tmp_path / "external", "external", snapshots={"run": snapshots}, related={"run": ledger})
    evaluation = evaluate(ledger, parent, "shared")
    external.append(event("attempt_started", "start", run_id="external", attempt_id="a"))
    external.append(
        event(
            "stage_result",
            "select",
            run_id="external",
            attempt_id="a",
            stage="select",
            status="completed",
            parent=parent,
            evaluation_refs=[{"run_id": "run", "evaluation_id": evaluation["event"]["evaluation_id"]}],
        )
    )
    assert external.query(snapshot=parent)[0]["event"]["parent"]["run_id"] == "run"
    assert ledger.query(snapshot=parent, kind="snapshot_recorded")[0]["event"]["snapshot"] == parent


def test_queries_filter_without_deleting_failure_history(ledger):
    for failure_kind in ("operator", "infrastructure"):
        start(ledger, failure_kind)
        ledger.append(
            event(
                "attempt_finished",
                failure_kind,
                attempt_id=failure_kind,
                status="failed",
                reason="failed",
                failure_kind=failure_kind,
            )
        )
    assert len(ledger.query(status="failed")) == 2
    assert len(ledger.query(status="failed", failure_kind="operator")) == 1
    assert len(ledger.history()) == 4
    with pytest.raises(EventValidationError, match="filter"):
        ledger.query(best="true")


def test_test_results_remain_raw_facts_and_are_not_operator_inputs(ledger, parent):
    evaluate(ledger, parent, "test-result", purpose="test")
    assert len(ledger.history()) == 1
    assert ledger.operator_history() == []
    start(ledger)
    with pytest.raises(EventValidationError, match="Test"):
        ledger.append(
            event(
                "stage_result",
                "leak",
                attempt_id="attempt",
                stage="rollout",
                status="completed",
                evaluation_refs=[{"run_id": "run", "evaluation_id": "test-result"}],
            )
        )


def test_redaction_preserves_usage_counts_and_scrubs_structured_artifacts(tmp_path):
    ledger = Archive(tmp_path, "run", secrets=("credential-value",))
    artifact = ledger.write_json_artifact(
        "details/config.json",
        {
            "api_key": "credential-value",
            "headers": {"Authorization": "Bearer credential-value"},
            "prompt_tokens": 0,
        },
    )
    request = event(
        "attempt_started",
        "start",
        attempt_id="a",
        artifacts=[artifact],
        metadata={
            "password": "other-secret",
            "nested": [{"token": "another-secret"}],
            "completion_tokens": 0,
        },
        reason="request used credential-value",
    )
    with pytest.raises(EventValidationError, match="Redact"):
        ledger.append(request)
    prepared = ledger.redact_event(request)
    saved = ledger.append(prepared)
    assert ledger.append(prepared) == saved
    assert request["metadata"]["password"] == "other-secret"
    raw = ledger.path.read_text() + (tmp_path / artifact["path"]).read_text()
    assert "credential-value" not in raw
    assert "other-secret" not in raw and "another-secret" not in raw
    assert ledger.get("start")["event"]["metadata"]["completion_tokens"] == 0
    assert "[REDACTED]" in raw


def test_artifact_publication_precedes_reference_and_never_overwrites(ledger):
    artifact = ledger.write_artifact("details/report.bin", b"complete\x00bytes")
    assert ledger.write_artifact("details/report.bin", b"complete\x00bytes") == artifact
    with pytest.raises(ArchiveError):
        ledger.write_artifact("details/report.bin", b"different")
    assert (ledger.directory / artifact["path"]).read_bytes() == b"complete\x00bytes"
    with pytest.raises(ArchivePaused):
        start(ledger)
    ledger.reload()
    start(ledger)
    ledger.append(
        event(
            "stage_result",
            "diagnose",
            attempt_id="attempt",
            stage="diagnose",
            status="completed",
            artifacts=[artifact],
        )
    )
    assert ledger.get("diagnose")["event"]["artifacts"] == [artifact]


@pytest.mark.parametrize("path", ["../escape", "/absolute", "archive.jsonl", "a\\b"])
def test_invalid_artifact_paths_are_rejected(ledger, path):
    with pytest.raises(ArchiveError):
        ledger.write_artifact(path, b"content")
    assert not ledger.path.exists()


def test_unfinished_or_changed_artifact_cannot_publish_a_success_record(ledger):
    artifact = {"path": "missing.json", "sha256": "0" * 64}
    with pytest.raises(EventValidationError, match="Artifact"):
        ledger.append(event("attempt_started", "start", attempt_id="a", artifacts=[artifact]))
    assert not ledger.path.exists()
    artifact = ledger.write_artifact("details/report", b"complete")
    (ledger.directory / artifact["path"]).write_bytes(b"changed")
    with pytest.raises(EventValidationError, match="changed"):
        ledger.append(event("attempt_started", "start", attempt_id="a", artifacts=[artifact]))


def test_artifact_write_failure_leaves_no_success_record_and_retains_orphans(ledger, monkeypatch):
    ledger.history()
    original = storage.sync_directory
    (ledger.directory / "details").mkdir()
    with monkeypatch.context() as patch:

        def fail(directory):
            raise OSError("directory sync failed")

        patch.setattr(storage, "sync_directory", fail)
        with pytest.raises(ArchiveError):
            ledger.write_artifact("details/orphan", b"complete but unconfirmed")
    assert not ledger.path.exists()
    assert (ledger.directory / "details/orphan").read_bytes() == b"complete but unconfirmed"
    ledger.reload()
    assert ledger.history() == []
    assert storage.sync_directory is original


@pytest.mark.parametrize(
    "changes",
    [
        {"record_id": ""},
        {"occurred_at": "2026-11-04"},
        {"kind": "unknown"},
        {"metrics": {"score": float("nan")}},
    ],
)
def test_invalid_events_fail_before_append_without_becoming_corruption(ledger, changes):
    with pytest.raises(EventValidationError):
        ledger.append({**event("attempt_started", "start", attempt_id="a"), **changes})
    assert not ledger.path.exists()
    assert ledger.history() == []


def test_missing_attempt_and_unknown_snapshot_references_are_event_errors(ledger):
    with pytest.raises(EventValidationError, match="start"):
        ledger.append(event("stage_result", "s", attempt_id="missing", stage="select", status="completed"))
    with pytest.raises(EventValidationError, match="Snapshot"):
        ledger.append(event("snapshot_recorded", "unknown", snapshot={"run_id": "run", "snapshot_id": "0" * 64}))
    assert ledger.history() == []


def test_missing_gate_associations_cannot_publish_promotion(ledger, parent, candidate):
    terminal = promotion(ledger, parent, candidate)
    terminal["evaluation_refs"] = terminal["evaluation_refs"][:1]
    with pytest.raises(EventValidationError, match="Promotion requires"):
        ledger.append(terminal)
    assert ledger.accepted_versions() == []


def test_second_terminal_and_changed_attempt_parent_are_rejected(ledger, parent, candidate):
    start(ledger)
    ledger.append(
        event(
            "stage_result",
            "select",
            attempt_id="attempt",
            stage="select",
            status="completed",
            parent=parent,
        )
    )
    with pytest.raises(EventValidationError, match="parent reference changed"):
        ledger.append(
            event(
                "stage_result",
                "other-parent",
                attempt_id="attempt",
                stage="rollout",
                status="completed",
                parent=candidate,
            )
        )
    ledger.append(
        event(
            "attempt_finished",
            "no-change",
            attempt_id="attempt",
            status="no_change",
            reason="no edit",
            parent=parent,
        )
    )
    with pytest.raises(EventValidationError, match="terminal"):
        ledger.append(
            event(
                "attempt_finished",
                "again",
                attempt_id="attempt",
                status="no_change",
                reason="repeat",
                parent=parent,
            )
        )


def test_local_concurrent_callers_are_serialized_without_duplicate_sequences(ledger):
    with ThreadPoolExecutor(max_workers=4) as pool:
        records = list(pool.map(lambda index: start(ledger, f"a-{index}"), range(20)))
    assert sorted(record["sequence"] for record in records) == list(range(1, 21))
    assert len(ledger.history()) == 20


def test_new_archive_append_syncs_file_then_directory_before_return(ledger, monkeypatch):
    ledger.history()
    calls = []
    original = os.fsync

    def observe(fd):
        calls.append("directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file")
        return original(fd)

    monkeypatch.setattr(os, "fsync", observe)
    start(ledger)
    # Windows flushes the file but cannot fsync a directory handle.
    assert calls == (["file"] if os.name == "nt" else ["file", "directory"])


def test_promotion_sync_failure_pauses_state_until_disk_is_checked(ledger, parent, candidate, monkeypatch):
    terminal = promotion(ledger, parent, candidate)
    with monkeypatch.context() as patch:

        def fail(fd):
            raise OSError("fsync failed")

        patch.setattr(os, "fsync", fail)
        with pytest.raises(ArchiveError, match="not confirmed"):
            ledger.append(terminal)
    with pytest.raises(ArchivePaused):
        ledger.accepted_versions()
    with pytest.raises(ArchivePaused):
        ledger.append(terminal)
    ledger.reload()
    assert ledger.accepted_versions() == [candidate]
    assert ledger.append(terminal) == ledger.get("promote")


def test_partial_append_pauses_and_can_only_be_explicitly_repaired(ledger, monkeypatch):
    start(ledger)
    original = os.fdopen

    class PartialWriter:
        def __init__(self, stream):
            self.stream = stream

        def write(self, payload):
            self.stream.write(payload[: len(payload) // 2])
            self.stream.flush()
            raise OSError("write interrupted")

    @contextmanager
    def open_partial(fd, mode):
        with original(fd, mode) as stream:
            yield PartialWriter(stream) if mode == "ab" else stream

    terminal = event(
        "attempt_finished",
        "failed",
        attempt_id="attempt",
        status="failed",
        reason="worker failed",
        failure_kind="operator",
    )
    with monkeypatch.context() as patch:
        patch.setattr(os, "fdopen", open_partial)
        with pytest.raises(ArchiveError):
            ledger.append(terminal)
    with pytest.raises(ArchiveCorruption) as error:
        ledger.reload()
    assert error.value.tail
    wrapper = ledger.repair_tail()
    assert wrapper["event"]["kind"] == "corrupted_record"
    assert ledger.attempt("attempt")["terminal"] is None
    assert ledger.append(terminal)["sequence"] == 3


@pytest.mark.parametrize(
    ("idx", "tail"),
    [
        (0, b'{"kind":"attempt_finished","status":"promoted"'),
        (1, b'{"message":"unfinished\xe4\xb8'),
    ],
)
def test_repair_retains_raw_tail_and_never_invents_terminal_or_promotion(tmp_path, idx, tail):
    ledger = Archive(tmp_path / f"tail-{idx}", "run", snapshots={})
    start(ledger)
    prefix = ledger.path.read_bytes()
    with ledger.path.open("ab") as stream:
        stream.write(tail)
    with pytest.raises(ArchiveCorruption):
        ledger.reload()
    wrapper = ledger.repair_tail()
    raw = wrapper["event"]["raw"]
    restored = raw["data"].encode("utf-8") if raw["encoding"] == "utf-8" else base64.b64decode(raw["data"])
    assert restored == tail
    assert ledger.path.read_bytes().startswith(prefix)
    assert len(ledger.query(kind="corrupted_record")) == 1
    assert ledger.attempt("attempt")["terminal"] is None
    assert ledger.accepted_versions() == []
    assert len(ledger.operator_history()) == 1
    assert ledger.repair_tail() is None


def test_middle_corruption_is_never_truncated_or_wrapped(ledger):
    first = start(ledger)
    second = start(ledger, "other")
    data = storage.encode_json(first) + b"\nBROKEN\n" + storage.encode_json(second) + b"\n"
    ledger.path.write_bytes(data)
    with pytest.raises(ArchiveCorruption) as error:
        ledger.repair_tail()
    assert not error.value.tail
    assert ledger.path.read_bytes() == data


@pytest.mark.parametrize("optimize", ["missing_field", "bad_type", "bad_reference", "bad_sequence"])
def test_complete_invalid_json_event_is_not_tail_corruption(tmp_path, optimize):
    ledger = Archive(tmp_path / optimize, "run", snapshots={})
    record = start(ledger)
    if optimize == "missing_field":
        del record["event"]["attempt_id"]
    elif optimize == "bad_type":
        record["event"]["attempt_id"] = 4
    elif optimize == "bad_reference":
        record["event"] = event(
            "snapshot_recorded", "snapshot", snapshot={"run_id": "run", "snapshot_id": "0" * 64}
        )
    else:
        record["sequence"] = True
    data = storage.encode_json(record) + b"\n"
    ledger.path.write_bytes(data)
    with pytest.raises(EventValidationError):
        ledger.reload()
    with pytest.raises(EventValidationError):
        ledger.repair_tail()
    assert ledger.path.read_bytes() == data


@pytest.mark.parametrize("point", ["before_replace", "after_replace"])
def test_repair_failure_keeps_original_or_complete_replacement(tmp_path, monkeypatch, point):
    ledger = Archive(tmp_path / point, "run", snapshots={})
    start(ledger)
    original_bytes = ledger.path.read_bytes() + b'{"unfinished":'
    ledger.path.write_bytes(original_bytes)
    original_replace = storage._replace_once

    def fail_replace(source, destination, _orig=original_replace, _pt=point):
        if _pt == "after_replace":
            _orig(source, destination)
        raise OSError("interrupted replacement")

    with monkeypatch.context() as patch:
        patch.setattr(storage, "_replace_once", fail_replace)
        with pytest.raises(ArchiveError):
            ledger.repair_tail()
    with pytest.raises(ArchivePaused):
        start(ledger, "next")
    if point == "before_replace":
        assert ledger.path.read_bytes() == original_bytes
        ledger.repair_tail()
    else:
        ledger.reload()
    assert len(ledger.query(kind="corrupted_record")) == 1
    assert not list(ledger.directory.glob(".archive-*"))


def test_success_response_lost_after_real_process_sync_is_idempotently_recovered(ledger):
    request = event("attempt_started", "lost-response", attempt_id="a")
    script = """
import json, os, sys
from pathlib import Path
from corsi.substrate.storage.archive import Archive
archive = Archive(Path(sys.argv[1]), 'run')
archive.history()
original = os.fsync
def exit_after_sync(fd):
    original(fd)
    os._exit(23)
os.fsync = exit_after_sync
archive.append(json.loads(sys.argv[2]))
"""
    completed = subprocess.run(
        [sys.executable, "-c", script, str(ledger.directory), json.dumps(request)],
        capture_output=True,
        timeout=10,
    )
    assert completed.returncode == 23, completed.stderr.decode()
    saved = ledger.get("lost-response")
    assert saved is not None
    assert ledger.append(request) == saved
    assert len(ledger.history()) == 1


def test_valid_final_json_without_newline_is_preserved_when_appending(ledger):
    first = start(ledger)
    ledger.path.write_bytes(storage.encode_json(first))
    ledger.reload()
    assert ledger.repair_tail() is None
    start(ledger, "second")
    assert len(ledger.path.read_bytes().splitlines()) == 2
    assert ledger.history()[0] == first


def test_later_offline_evaluation_is_a_fact_without_changing_attempt_terminal(ledger, parent):
    start(ledger)
    terminal = ledger.append(
        event(
            "attempt_finished",
            "failed",
            attempt_id="attempt",
            status="failed",
            reason="worker failed",
            failure_kind="operator",
        )
    )
    evaluate(ledger, parent, "offline", purpose="test", attempt_id="attempt")
    assert ledger.attempt("attempt")["terminal"] == terminal
    assert len(ledger.query(purpose="test")) == 1
    assert all(record["event"].get("purpose") != "test" for record in ledger.operator_history())


def test_missing_previously_recorded_result_prevents_new_promotion(ledger, parent, candidate):
    terminal = promotion(ledger, parent, candidate)
    artifact = ledger.evaluation("candidate-val")["event"]["artifacts"][0]
    (ledger.directory / artifact["path"]).unlink()
    with pytest.raises(EventValidationError, match="Artifact is not ready"):
        ledger.append(terminal)
    assert ledger.get("promote") is None
    assert ledger.accepted_versions() == []


def test_multiple_attempts_can_accept_the_same_snapshot_without_duplicate_version_state(ledger, parent, candidate):
    first = promotion(ledger, parent, candidate)
    ledger.append(first)
    start(ledger, "second")
    ledger.append({**first, "record_id": "second-promotion", "attempt_id": "second"})
    assert len(ledger.query(status="promoted")) == 2
    assert ledger.accepted_versions() == [candidate]


def test_artifact_symlink_and_ancestor_symlink_are_rejected(ledger, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_bytes(b"private")
    try:
        (ledger.directory / "link").symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            pytest.skip("Windows requires symlink privileges or Developer Mode")
        raise
    with pytest.raises(ArchiveError):
        ledger.write_artifact("link/secret", b"overwrite")
    assert (outside / "secret").read_bytes() == b"private"
    ledger.reload()
    (ledger.directory / "file-link").symlink_to(outside / "secret")
    with pytest.raises(EventValidationError, match="Artifact is not ready"):
        ledger.append(
            event(
                "attempt_started",
                "start",
                attempt_id="a",
                artifacts=[{"path": "file-link", "sha256": "0" * 64}],
            )
        )
    assert not ledger.path.exists()


@pytest.mark.parametrize("payload", [b'{"sequence":1,"sequence":2,"event":{}}\n', b'{"sequence":NaN,"event":{}}\n'])
def test_duplicate_fields_and_nonfinite_json_are_contract_errors_not_repairable_tails(ledger, payload):
    ledger.path.write_bytes(payload)
    with pytest.raises(EventValidationError):
        ledger.repair_tail()
    assert ledger.path.read_bytes() == payload


def test_complete_raw_wrapper_with_bad_base64_cannot_be_repaired_into_a_valid_fact(ledger):
    wrapper = {
        "sequence": 1,
        "event": event(
            "corrupted_record",
            "broken",
            reason="test",
            raw={"encoding": "base64", "data": "invalid%%%"},
        ),
    }
    payload = storage.encode_json(wrapper) + b"\n"
    ledger.path.write_bytes(payload)
    with pytest.raises(EventValidationError, match="Base64"):
        ledger.repair_tail()
    assert ledger.path.read_bytes() == payload


def test_reload_sync_failure_does_not_release_the_paused_writer(ledger, monkeypatch):
    start(ledger)
    with monkeypatch.context() as patch:

        def fail(fd):
            raise OSError("sync failure")

        patch.setattr(os, "fsync", fail)
        with pytest.raises(ArchiveError, match="reload"):
            ledger.reload()
    with pytest.raises(ArchivePaused):
        ledger.history()
    ledger.reload()
    assert len(ledger.history()) == 1


def test_external_file_change_requires_explicit_reload_before_new_append(ledger):
    start(ledger)
    with ledger.path.open("ab") as stream:
        stream.write(b'{"interrupted":')
    with pytest.raises(ArchiveError, match="not confirmed"):
        start(ledger, "next")
    with pytest.raises(ArchivePaused):
        start(ledger, "next")
    ledger.repair_tail()
    assert start(ledger, "next")["sequence"] == 3


def test_real_snapshot_edit_and_archive_acceptance_round_trip(ledger, snapshots, parent):
    from dataclasses import asdict

    from corsi.contracts.models import ScopeSpec
    from corsi.substrate.storage.scope_guard import ScopeGuard

    parent_snapshot = snapshots.load(parent["snapshot_id"])
    ledger.append(event("snapshot_recorded", "root", snapshot=parent))
    start(ledger)
    ledger.append(
        event(
            "stage_result",
            "select",
            attempt_id="attempt",
            stage="select",
            status="completed",
            parent=parent,
        )
    )
    with snapshots.edit(parent_snapshot, ScopeGuard(ScopeSpec(("operator.py",)))) as workspace:
        workspace.write_bytes("operator.py", b"actual candidate bytes")
        result = snapshots.create_candidate(parent_snapshot, workspace)
    child = {"run_id": "run", "snapshot_id": result.snapshot.snapshot_id}
    diff = ledger.write_json_artifact("details/diff.json", [asdict(change) for change in result.diff])
    ledger.append(event("snapshot_recorded", "child", snapshot=child, attempt_id="attempt"))
    ledger.append(
        event(
            "stage_result",
            "optimize",
            attempt_id="attempt",
            stage="optimize",
            status="completed",
            parent=parent,
            candidate=child,
            artifacts=[diff],
        )
    )
    evaluate(ledger, parent, "parent-result")
    evaluate(ledger, child, "child-result")
    ledger.append(
        event(
            "attempt_finished",
            "accepted",
            attempt_id="attempt",
            status="promoted",
            reason="Gate accepted",
            parent=parent,
            candidate=child,
            evaluation_refs=[
                {"run_id": "run", "evaluation_id": "parent-result"},
                {"run_id": "run", "evaluation_id": "child-result"},
            ],
        )
    )
    reopened = Archive(ledger.directory, "run", snapshots={"run": snapshots})
    assert reopened.accepted_versions() == [child]
    assert snapshots.load(child["snapshot_id"]).files["operator.py"].content == b"actual candidate bytes"
    assert snapshots.load(parent["snapshot_id"]) == parent_snapshot
    assert len(reopened.query(attempt_id="attempt", stage="optimize")) == 1
