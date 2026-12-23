# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""C output publication stays cheap while the main journal validates references."""

import json

import pytest

from corsi.adapters.target.harness.agent import _TaskArtifacts
from corsi.contracts.models import FileState
from corsi.substrate.storage.archive import Archive, ArchiveError, EventValidationError
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot


def evaluation(snapshot, artifact):
    return dict(
        run_id="run",
        record_id="eval",
        kind="evaluation_recorded",
        occurred_at="2026-11-19T11:00:00+08:00",
        evaluation_id="baseline",
        snapshot=dict(run_id="run", snapshot_id=snapshot.snapshot_id),
        purpose="val",
        conditions=dict(
            split="val",
            task_ids=["task"],
            task_set_id="set",
            grader_id="grader",
            runtime_id="runtime",
        ),
        artifacts=[artifact],
    )


@pytest.mark.parametrize("tamper", [True])
def test_main_archive_still_checks_published_output(tmp_path, tamper):
    store = SnapshotStore(tmp_path, FileRules(lambda _: True, "all"))
    snapshot = store.save(build_snapshot({"prompt.md": FileState(b"prompt")}))
    publisher = _TaskArtifacts(tmp_path, "run")
    artifact = publisher.write_json_artifact("agent-outputs/answer.json", dict(answer="42"))
    assert artifact["path"] == "agent-outputs/answer.json"
    assert not (tmp_path / "agent-outputs/archive.jsonl").exists()
    if tamper:
        (tmp_path / artifact["path"]).write_text('{"answer":"changed"}')
    ledger = Archive(tmp_path, "run", snapshots={"run": store})
    if tamper:
        with pytest.raises(EventValidationError, match="Artifact content changed"):
            ledger.append(evaluation(snapshot, artifact))
    else:
        ledger.append(evaluation(snapshot, artifact))
        restored = Archive(tmp_path, "run", snapshots={"run": store}, read_only=True)
        assert restored.history()[0]["event"]["artifacts"] == [artifact]
        assert json.loads((tmp_path / artifact["path"]).read_text()) == dict(answer="42")


def test_publication_does_not_replay_or_repair_main_history(tmp_path):
    journal = tmp_path / "archive.jsonl"
    # Damage in the middle must fail; a final partial line may be read as a tail.
    journal.write_bytes(b"invalid history\n{}\n")
    artifact = _TaskArtifacts(tmp_path, "run").write_json_artifact("agent-outputs/uncommitted.json", dict(answer="42"))
    assert (tmp_path / artifact["path"]).is_file()
    assert journal.read_bytes() == b"invalid history\n{}\n"
    with pytest.raises(ArchiveError):
        Archive(tmp_path, "run", read_only=True).history()


@pytest.mark.parametrize("path", ["agent-outputs/../outside.json"])
def test_output_publisher_rejects_escape_and_journal_overwrite(tmp_path, path):
    with pytest.raises((ArchiveError, ValueError)):
        _TaskArtifacts(tmp_path, "run").write_json_artifact(path, {})
    assert not (tmp_path / "outside.json").exists()


def test_output_directory_symlink_is_rejected(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "agent-outputs").symlink_to(outside, target_is_directory=True)
    with pytest.raises((ArchiveError, ValueError)):
        _TaskArtifacts(tmp_path, "run").write_json_artifact("agent-outputs/answer.json", {})
    assert not (outside / "answer.json").exists()
