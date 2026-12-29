# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline reporting tests for external orchestrators without importing external modules."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from corsi.contracts.methods import audit_eligible, completed
from corsi.lab.tools.rsi_lab_core import round_plan
from corsi.report import recipe_comparison, reporting
from corsi.report.publication import _final, _render

pytestmark = pytest.mark.unit

_MISSING_MOD = "nonexistent_external_orchestrator_pkg_xyz.orch"


def _write_json_artifact(run_dir: Path, rel_path: str, payload: dict) -> dict:
    data = json.dumps(payload).encode("utf-8")
    target = run_dir / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return {"path": rel_path, "sha256": hashlib.sha256(data).hexdigest()}


def _make_direct_workspace_archive(run_dir: Path, *, orchestrator: dict, reason: str) -> str:
    from corsi.contracts.models import FileState
    from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot

    run_dir.mkdir(parents=True, exist_ok=True)
    store = SnapshotStore(run_dir, FileRules(lambda _: True, "test"), create=True)
    root_snap = store.save(build_snapshot({"solution.py": FileState(b"print(0)\n")}))
    snap_id = root_snap.snapshot_id
    identity = {
        "run_id": "ext-run-1",
        "config": {
            "name": "ext-demo",
            "loop": {
                "max_attempts": 5,
                "budget": {"currency": "USD", "cost_basis": "estimate"},
            },
            "orchestrator": orchestrator,
        },
        "implementations": {},
        "fixed_operator_stages": ["diagnose"],
    }
    id_ref = _write_json_artifact(run_dir, "runtime/identity.json", identity)
    root_ref = _write_json_artifact(run_dir, "runtime/root.json", {"root_id": snap_id})
    fin_ref = _write_json_artifact(
        run_dir,
        "runtime/finished.json",
        {
            "status": "finished",
            "reason": reason,
            "selected_version": snap_id,
            "versions": [snap_id],
        },
    )
    conditions = {
        "split": "test",
        "task_ids": ["test-1"],
        "task_set_id": "ts-1",
        "grader_id": "local-command:v1",
        "runtime_id": "rt-1",
    }
    eval_report = {
        "kind": "report",
        "report": {
            "run_id": "ext-run-1",
            "evaluation_id": "test-audit",
            "snapshot_id": snap_id,
            "split": "test",
            "complete": True,
            "coverage": 1,
            "metrics": {"score": 1.0},
            "conditions": {**conditions, "primary_metric": "score"},
            "items": [],
        },
    }
    eval_ref = _write_json_artifact(run_dir, "runtime/eval-test.json", eval_report)

    events = [
        {
            "record_id": "evt-identity",
            "run_id": "ext-run-1",
            "occurred_at": "2026-12-24T00:00:00+00:00",
            "kind": "runtime_recorded",
            "artifacts": [id_ref],
            "metadata": {"key": "recipe:identity"},
        },
        {
            "record_id": "evt-root",
            "run_id": "ext-run-1",
            "occurred_at": "2026-12-24T00:00:01+00:00",
            "kind": "runtime_recorded",
            "artifacts": [root_ref],
            "metadata": {"key": "recipe:root"},
        },
        {
            "record_id": "evt-snap",
            "run_id": "ext-run-1",
            "occurred_at": "2026-12-24T00:00:02+00:00",
            "kind": "snapshot_recorded",
            "snapshot": {"run_id": "ext-run-1", "snapshot_id": snap_id},
        },
        {
            "record_id": "evt-finished",
            "run_id": "ext-run-1",
            "occurred_at": "2026-12-24T00:00:03+00:00",
            "kind": "runtime_recorded",
            "artifacts": [fin_ref],
            "metadata": {"key": "run:finished"},
        },
        {
            "record_id": "evt-test-audit",
            "run_id": "ext-run-1",
            "occurred_at": "2026-12-24T00:00:04+00:00",
            "kind": "evaluation_recorded",
            "evaluation_id": "test-audit",
            "snapshot": {"run_id": "ext-run-1", "snapshot_id": snap_id},
            "purpose": "test",
            "conditions": conditions,
            "metrics": {"score": 1.0},
            "artifacts": [eval_ref],
            "metadata": {"report_path": eval_ref["path"]},
        },
    ]
    rows = []
    for seq, event in enumerate(events, start=1):
        rows.append(json.dumps({"sequence": seq, "event": event}))
    (run_dir / "archive.jsonl").write_text("\n".join(rows) + "\n", encoding="utf-8")
    return snap_id


def test_completed_and_audit_eligible_accept_external_normal_endings():
    report = {"complete_read": True, "selected_version": "snap-1", "reason": "target_reached"}
    assert completed(report) is False
    assert (
        completed(
            report,
            recipe={"orchestrator": {"module": _MISSING_MOD, "name": "Orch", "normal_endings": ["target_reached"]}},
        )
        is True
    )
    assert completed(report, config={"orchestrator_normal_endings": ["target_reached"]}) is True
    assert audit_eligible(report, config={"orchestrator_normal_endings": ["target_reached"]}) is True


def test_reporting_and_publication_read_external_orchestrator_without_import(tmp_path: Path):
    run_dir = tmp_path / "ext-run"
    orch = {
        "module": _MISSING_MOD,
        "name": "TargetSeekingOrchestrator",
        "normal_endings": ["target_reached"],
        "operators": {"diagnose": {"module": "missing.ops", "name": "Diag"}},
    }
    _make_direct_workspace_archive(run_dir, orchestrator=orch, reason="target_reached")

    report = reporting.read_report(run_dir)
    assert _MISSING_MOD not in sys.modules
    assert report["recipe"]["orchestrator"] == f"{_MISSING_MOD}:TargetSeekingOrchestrator"
    assert report["recipe"]["orchestrator_normal_endings"] == ["target_reached"]
    assert report["reason"] == "target_reached"

    config = {
        "method": report["recipe"]["orchestrator"],
        "orchestrator_normal_endings": report["recipe"]["orchestrator_normal_endings"],
    }
    final = _final(report, config)
    assert final is not None
    assert final["evaluation_id"] == "test-audit"

    rendered = _render(run_dir, None, report, None)
    assert _MISSING_MOD not in sys.modules
    assert rendered["final_complete"] is True
    assert rendered["status"] == "stopped"


def test_recipe_comparison_arm_forwards_external_normal_endings():
    report = {
        "run_id": "r1",
        "complete_read": True,
        "selected_version": "snap-1",
        "reason": "target_reached",
        "recipe": {
            "orchestrator": f"{_MISSING_MOD}:TargetSeekingOrchestrator",
            "orchestrator_normal_endings": ["target_reached"],
        },
        "evaluations": [
            {
                "evaluation_id": "test-audit",
                "snapshot_id": "snap-1",
                "split": "test",
                "purpose": "test",
                "complete": True,
                "coverage": 1,
                "metrics": {"score": 1.0},
                "conditions": {"primary_metric": "score"},
            }
        ],
    }
    final, ctx = recipe_comparison._arm(report)
    assert _MISSING_MOD not in sys.modules
    assert final is not None
    assert ctx["evaluation_id"] == "test-audit"
    assert ctx["metrics"] == {"score": 1.0}


@pytest.mark.parametrize(
    ("name", "orch", "expected"),
    [
        ("builtin", {"use": "population", "operators": {}}, "population"),
        (
            "external",
            {"module": _MISSING_MOD, "name": "MyOrch", "operators": {}},
            f"{_MISSING_MOD}:MyOrch",
        ),
    ],
)
def test_records_optimization_flow_handles_external_and_builtin(tmp_path: Path, name: str, orch: dict, expected: str):
    from corsi.report import records

    run_dir = tmp_path / name
    run_dir.mkdir()
    identity = {
        "run_id": f"run-{name}",
        "config": {"orchestrator": orch, "loop": {"max_attempts": 1}},
    }
    id_ref = _write_json_artifact(run_dir, "runtime/identity.json", identity)
    fake_events = [
        {
            "record_id": "evt-1",
            "kind": "runtime_recorded",
            "metadata": {"key": "recipe:identity"},
            "artifacts": [id_ref],
        }
    ]
    with (
        patch.object(records, "_run_id", return_value=f"run-{name}"),
        patch.object(records, "events", return_value=fake_events),
        patch.object(records, "overview", return_value={"selected_version": None}),
        patch.object(records, "evaluation_progress", return_value=[]),
    ):
        payload = records.summary(run_dir)
    assert _MISSING_MOD not in sys.modules
    assert payload["optimization_flow"] == expected


def test_rsi_lab_core_round_plan_handles_external_orchestrator_without_import():
    recipe = {
        "orchestrator": {
            "module": _MISSING_MOD,
            "name": "TargetSeekingOrchestrator",
            "config": {"target_score": 1.0},
        }
    }
    result = round_plan({"max_attempts": 5}, recipe)
    assert _MISSING_MOD not in sys.modules
    assert isinstance(result, dict)
    assert json.dumps(result)
