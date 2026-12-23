# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Native read views retain public validation and live-prefix semantics."""

import json
import os
import subprocess
import sys

import pytest

from corsi.contracts.models import FileState
from corsi.kernel.state.journal import Journal
from corsi.report import reading_view as view
from corsi.report.reporting import read_report as public_report
from corsi.substrate.storage.archive import Archive, ArchiveError
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot
from tests.support.paths import PROJECT
from tests.unit_tests.reports.pair_conditions import identity, score_conditions


@pytest.fixture
def recorded(tmp_path):
    root = tmp_path / "run"
    store = SnapshotStore(root, FileRules(lambda _: True, "all"))
    snapshot = store.save(build_snapshot({"solver.py": FileState(b"pass\n")}))
    ledger = Archive(root, "run", snapshots={"run": store})
    journal = Journal(ledger)
    journal.put(
        "recipe:identity",
        identity("run", benchmark=dict(module="missing_benchmark", name="Grader")),
    )
    ledger.append(
        dict(
            kind="snapshot_recorded",
            run_id="run",
            record_id="root",
            occurred_at="2026-11-19T15:00:00+08:00",
            snapshot=dict(run_id="run", snapshot_id=snapshot.snapshot_id),
        )
    )
    (root / "preparation").mkdir()
    prices = PROJECT / "corsi/substrate/model/model_prices.example.yaml"
    (root / "preparation/prices.yaml").write_bytes(prices.read_bytes())
    return root, ledger, journal


def test_cli_reads_committed_declared_metric_and_unknown_usage_without_grader(recorded):
    from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder
    from corsi.kernel.state.run import publish
    from corsi.substrate.metering.llm_meter import CallContext, UsageMeter, UsageRecorder

    root, ledger, journal = recorded
    publish(root)
    conditions = score_conditions(elapsed=True)
    prepared = dict(
        conditions,
        grader_id=conditions["grader"],
        runtime_id=conditions["runtime"],
        execution={},
        grading={"private_fixture": "NEVER_RENDER"},
    )
    del prepared["grader"], prepared["runtime"]
    with view.reading_scope():
        partial = view.read_report(root)
        assert partial["benchmark"] == {} and partial["task_counts"] is None
        journal.put(
            "recipe:benchmark",
            dict(
                schema_version=2,
                conditions=prepared,
                public_artifacts=[],
                private_artifacts=[],
                tasks=[dict(task_id="one", content_id="one", split="val", public_input={})],
            ),
        )
        assert view.read_report(root) == partial
    assert view.read_report(root)["benchmark"]["primary_metric"] == "elapsed"
    snapshot = ledger.query(kind="snapshot_recorded")[0]["event"]["snapshot"]["snapshot_id"]
    meter = UsageMeter("run", UsageRecorder(ledger))
    for purpose, mode, tokens in (
        ("target_usage", "external", dict(output_tokens=12)),
        ("grading_usage", "none", None),
    ):
        meter.record(
            purpose,
            CallContext(
                run_id="run",
                purpose=purpose,
                stage=purpose,
                evaluation_id="latency",
                snapshot_id=snapshot,
            ),
            tokens,
            metering=mode,
            call_count=None,
            provider="fixture",
            model="offline",
        )
    EvaluationRecorder(ledger)(
        dict(
            kind="report",
            report=dict(
                run_id="run",
                evaluation_id="latency",
                snapshot_id=snapshot,
                split="val",
                conditions=dict(conditions, tasks=[["one", "one"]]),
                conditions_id="latency",
                attempt_id=None,
                metrics=dict(elapsed=3),
                complete=True,
                coverage=1.0,
                items=[],
            ),
        )
    )
    result = subprocess.run(
        [sys.executable, "-m", "corsi", "report", "--output", str(root), "--format", "json"],
        check=True,
        capture_output=True,
        text=True,
        env=os.environ.copy(),
    )
    report = json.loads(result.stdout)
    assert report["evaluations"][0]["formatted_metrics"] == {"elapsed": {"label": "Elapsed", "value": "3 s"}}
    assert report["usage"]["known_tokens"] == 12 and report["usage"]["incomplete_usage"] == 2
    assert report["usage_context"]["deterministic_grading_records"] == 1
    assert report["usage_context"]["incomplete_usage"] == 1 and "NEVER_RENDER" not in result.stdout


def test_public_read_rejects_previous_record_format(recorded):
    root, _, _ = recorded
    (root / "run-format.json").write_text(
        json.dumps(
            dict(
                schema_version=1,
                record_format="recipe-v1-orchestrator",
                framework_version="fixture",
            )
        )
    )
    with pytest.raises(ValueError, match="record_format"):
        public_report(root)


def test_new_operation_rejects_tampering(recorded):
    root, ledger, _ = recorded
    assert view.read_report(root) == public_report(root)
    artifact = ledger.history()[0]["event"]["artifacts"][0]["path"]
    (root / artifact).write_text('{"tampered":true}')
    with pytest.raises(ArchiveError):
        view.read_report(root)


def test_one_operation_keeps_one_prefix_and_next_sees_append(recorded):
    root, _, journal = recorded
    with view.reading_scope():
        first = view.read_report(root)
        journal.put("after", dict(value=1))
        assert view.read_report(root) == first
        with pytest.raises(ValueError, match="mix committed prefixes"):
            view.reading_directory(root, sequence=first["sequence"] + 1)
    assert view.read_report(root)["sequence"] == first["sequence"] + 1


def test_unsafe_artifact_paths_are_not_followed(recorded, tmp_path):
    kind = "symlink"
    root, ledger, _ = recorded
    artifact = ledger.history()[0]["event"]["artifacts"][0]["path"]
    outside = tmp_path / "private.json"
    outside.write_text("private")
    if kind == "symlink":
        (root / artifact).unlink()
        (root / artifact).symlink_to(outside)
    else:
        lines = (root / "archive.jsonl").read_text().splitlines()
        event = json.loads(lines[0])
        event["event"]["artifacts"][0]["path"] = "../private.json"
        lines[0] = json.dumps(event)
        (root / "archive.jsonl").write_text("\n".join(lines) + "\n")
    with pytest.raises((OSError, ValueError, ArchiveError)):
        view.read_report(root)


def test_reading_view_includes_cas_objects_for_snapshot_load(recorded):
    root, ledger, _ = recorded
    snapshot_id = ledger.query(kind="snapshot_recorded")[0]["event"]["snapshot"]["snapshot_id"]
    source_store = SnapshotStore(root, FileRules(lambda _: True, "all"), create=False)
    expected_snapshot = source_store.load(snapshot_id)
    expected_objects = source_store.referenced_object_paths([snapshot_id])
    assert expected_objects
    with view.reading_scope():
        native = view.reading_directory(root)
        for rel in expected_objects:
            assert (native / rel).is_file()
        loaded = SnapshotStore(native, FileRules(lambda _: True, "all"), create=False).load(snapshot_id)
        assert loaded == expected_snapshot
