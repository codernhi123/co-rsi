# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for the five-in-one RunState / StateView facade."""

import hashlib
from pathlib import Path

import pytest

from corsi.contracts.interfaces import InvalidInsightError, StatePermissionError
from corsi.contracts.models import (
    DecisionSummary,
    DiffStat,
    FileState,
    Insight,
    ScopeSpec,
    Snapshot,
    ValScore,
)
from corsi.kernel.state.journal import Journal
from corsi.kernel.state.run_state import RunState
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore


def _make_snapshot(snap_id: str, files: dict[str, bytes], *, parent_id: str | None = None, root_id: str | None = None):
    return Snapshot(
        snapshot_id=snap_id,
        parent_id=parent_id,
        root_id=root_id or snap_id,
        files={path: FileState(content) for path, content in files.items()},
    )


def _setup_state(tmp_path: Path):
    run_dir = tmp_path / "run"
    archive = Archive(run_dir, "run-test-1")
    journal = Journal(archive)
    snapshots = SnapshotStore(run_dir, FileRules(lambda _: True, "test"), run_id="run-test-1")
    scope = ScopeGuard(ScopeSpec(editable_globs=("prompts/**", "skills/**"), readonly_globs=("README.md",)))
    state = RunState(archive=archive, journal=journal, snapshots=snapshots, scope=scope)
    return run_dir, archive, journal, snapshots, scope, state


def test_records_dual_tier_lifecycle_and_pin_upgrade(tmp_path: Path):
    _, archive, _, snapshots, _, state = _setup_state(tmp_path)
    root_id = hashlib.sha256(b"root").hexdigest()
    cand_id = hashlib.sha256(b"cand-1").hexdigest()
    parent2_id = hashlib.sha256(b"parent-2").hexdigest()
    merged_id = hashlib.sha256(b"merged").hexdigest()

    state.register_root(root_id)
    assert state.record(root_id).tier == "retained"

    state.record_scratch(
        "opt-1",
        cand_id,
        base_snapshot_id=root_id,
        origin_parent_id=root_id,
        step_key="s0:opt0",
        focus_paths=("prompts/main.md",),
        intent="improve clarity",
        diff_fingerprint="fp-1",
        diff_stat=DiffStat(files_changed=1, lines_added=2, lines_deleted=1),
    )
    assert state.record(cand_id).tier == "scratch"
    assert state.record(root_id).child_scratch_count == 1
    assert state.records(tiers=("retained",)) == (state.record(root_id),)
    assert state.seen_diff_fingerprints() == frozenset({"fp-1"})

    pins_before = snapshots.pins.list_pins(run_id=archive.run_id)
    assert any(p.target_id == cand_id and p.reason == "active_scratch" for p in pins_before)

    state.attach_filter_decision("flt-1", cand_id, DecisionSummary("resource_guard", False, "reject", "too big"))
    assert state.record(cand_id).outcome == "rejected_by_filter"
    assert len(state.record(cand_id).filter_trail) == 1

    state.attach_rollout_scores(
        "roll-1",
        cand_id,
        train_metrics={"score": 0.7},
        train_task_scores={"t1": 1.0, "t2": 0.4},
    )
    assert state.record(cand_id).train_task_scores["t1"] == 1.0

    state.attach_gate_decision("gate-1", cand_id, DecisionSummary("gate", False, "reject", "below bar"))
    assert state.record(cand_id).outcome == "rejected_by_gate"
    assert state.record(cand_id).gate_summary is not None

    state.record_scratch("opt-p2", parent2_id, base_snapshot_id=root_id, origin_parent_id=root_id, step_key="s1:p2")
    state.retain("ret-p2", parent2_id, parents=(root_id,), evidence_ids=("ev-p2",))
    state.record_scratch("opt-m", merged_id, base_snapshot_id=parent2_id, origin_parent_id=parent2_id, step_key="s2:m")
    promoted = state.retain("ret-m", merged_id, parents=(root_id, parent2_id), evidence_ids=("ev-m",))
    assert promoted.tier == "retained"
    assert promoted.parents == (root_id, parent2_id)
    assert state.record(root_id).child_retained_count == 2
    assert state.record(parent2_id).child_retained_count == 1

    pins_after = snapshots.pins.list_pins(run_id=archive.run_id)
    assert not any(p.target_id == merged_id and p.reason == "active_scratch" for p in pins_after)
    assert any(p.target_id == merged_id and p.reason == "retained_lineage" for p in pins_after)


def test_role_scoped_val_score_and_artifacts_guard(tmp_path: Path):
    _, archive, _, _, _, state = _setup_state(tmp_path)
    root_id = hashlib.sha256(b"root").hexdigest()
    state.register_root(root_id)
    val_row = ValScore(
        snapshot_id=root_id,
        evaluation_id="eval-val-1",
        conditions_id="cond-1",
        metrics={"score": 0.85},
        per_task_scores={"v1": 1.0},
    )
    state.record_val_score("eval-val-1", val_row)

    for allowed_role in ("select", "gate", "orchestrator"):  # test-lint: allow-loop (verify allowed roles on single seeded RunState)
        view = state.view_for(allowed_role)
        assert view.val_score(root_id) == val_row

    # Seed valid evaluation facts and verify artifacts() rejects val/test splits.
    import json

    from corsi.kernel.evaluation.evaluation_records import _evaluation_token

    def _write_report_fact(eval_id: str, split: str, task_id: str, *, public_feedback: dict | None = None) -> None:
        ev_dir = archive.directory / "evaluations" / _evaluation_token(archive.run_id, eval_id)
        ev_dir.mkdir(parents=True, exist_ok=True)
        item: dict = {
            "task_id": task_id,
            "repetition": 0,
            "snapshot_id": root_id,
            "status": "graded",
            "scores": {"score": 1.0},
            "score_source": "graded",
            "calls": [],
        }
        if public_feedback is not None:
            item["public_feedback"] = public_feedback
        report = {
            "run_id": archive.run_id,
            "evaluation_id": eval_id,
            "snapshot_id": root_id,
            "split": split,
            "conditions": {
                "tasks": [[task_id, "cid-1"]],
                "repetitions": 1,
                "seed": None,
                "grader": "test",
                "runtime": "test",
                "primary_metric": "score",
                "metrics": {
                    "score": {
                        "direction": "maximize",
                        "aggregation": "mean",
                        "source": "benchmark",
                        "failure_score": 0.0,
                        "unit": "ratio",
                        "label": "Score",
                        "description": "Primary test metric",
                    }
                },
                "grading_metering": {"mode": "none", "no_model": True},
                "execution_tokens_all_attempts": False,
                "failure_scores": {"score": 0.0},
                "execution_timeout": 10.0,
                "grading_timeout": 10.0,
            },
            "items": [item],
            "metrics": {"score": 1.0},
            "complete": True,
            "planned": 1,
            "valid": 1,
            "errors": 0,
            "cancelled": 0,
            "not_started": 0,
            "coverage": 1.0,
            "denominator": 1,
            "missing_policy": "failure_score",
            "failure_scored": 0,
        }
        (ev_dir / "0.json").write_text(json.dumps({"kind": "report", "report": report}), encoding="utf-8")

    _write_report_fact("eval-val-art", "val", "v1")
    with pytest.raises(StatePermissionError):
        state.view_for("diagnose").artifacts("eval-val-art", "v1")

    _write_report_fact("eval-train-art", "train", "t1", public_feedback={"error": "syntax error"})
    assert state.view_for("diagnose").artifacts("eval-train-art", "t1") == {"error": "syntax error"}


def test_insights_four_locks_and_supersedes(tmp_path: Path):
    _, _, _, _, _, state = _setup_state(tmp_path)
    root_id = hashlib.sha256(b"root").hexdigest()
    state.register_root(root_id)

    insight = Insight(
        insight_id="ignored-caller-key",
        kind="pitfall",
        scope_globs=("prompts/*.md",),
        summary="Avoid deleting citation instructions in prompt.",
        evidence_ids=(root_id,),
    )
    with pytest.raises(StatePermissionError):
        state.append_insights("ins-deny", (insight,), writer_allowed=False)

    with pytest.raises(InvalidInsightError):
        state.append_insights(
            "ins-empty-ev",
            (Insight(kind="pitfall", summary="Missing evidence", evidence_ids=()),),
            writer_allowed=True,
        )

    with pytest.raises(InvalidInsightError):
        state.append_insights(
            "ins-bad-ev",
            (Insight(kind="pitfall", summary="Fake evidence", evidence_ids=("nonexistent",)),),
            writer_allowed=True,
        )

    with pytest.raises(InvalidInsightError):
        state.append_insights(
            "ins-long",
            (Insight(kind="pitfall", summary="x" * 501, evidence_ids=(root_id,)),),
            writer_allowed=True,
        )

    committed = state.append_insights("ins-1", (insight,), writer_allowed=True)
    assert len(committed) == 1
    assert committed[0].insight_id != "ignored-caller-key"
    assert not hasattr(committed[0], "author")

    found = state.view_for("diagnose").insights(focus_paths=("prompts/system.md",), kinds=("pitfall",))
    assert found == committed
    assert state.view_for("diagnose").insights(focus_paths=("skills/other.py",), kinds=("pitfall",)) == ()

    replacement = Insight(
        kind="pattern",
        scope_globs=("prompts/*.md",),
        summary="Keep citation instruction concise and explicit.",
        evidence_ids=(root_id,),
        supersedes=(committed[0].insight_id,),
    )
    state.append_insights("ins-2", (replacement,), writer_allowed=True)
    assert state.view_for("diagnose").insights(focus_paths=("prompts/system.md",), kinds=("pitfall",)) == ()
    patterns = state.view_for("diagnose").insights(focus_paths=("prompts/system.md",), kinds=("pattern",))
    assert len(patterns) == 1
    assert patterns[0].summary == replacement.summary


def _capture_root(tmp_path: Path, snapshots: SnapshotStore, files: dict[str, bytes]) -> Snapshot:
    src = tmp_path / "seed"
    src.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        dest = src / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)
    return snapshots.capture(src, tuple(files.keys()))


def test_slot_state_isolation_and_resume_replay(tmp_path: Path):
    run_dir, archive, journal, snapshots, scope, state = _setup_state(tmp_path)
    root_snap = _capture_root(tmp_path, snapshots, {"prompts/main.md": b"hello\n", "README.md": b"doc\n"})
    state.register_root(root_snap.snapshot_id)
    state.record_scratch(
        "s0:opt",
        hashlib.sha256(b"scratch-1").hexdigest(),
        base_snapshot_id=root_snap.snapshot_id,
        origin_parent_id=root_snap.snapshot_id,
        step_key="s0:opt",
        intent="test resume",
        diff_fingerprint="fp-resume",
    )
    state.record_val_score(
        "ev-r",
        ValScore(
            snapshot_id=root_snap.snapshot_id,
            evaluation_id="ev-r",
            conditions_id="cond-r",
            metrics={"score": 0.9},
        ),
    )
    state.append_insights(
        "ins-r",
        (Insight(kind="hypothesis", scope_globs=("*",), summary="Try shorter prompts.", evidence_ids=(root_snap.snapshot_id,)),),
        writer_allowed=True,
    )
    state.save_slot_state("rollout", "k1", {"cursor": 4}, revision=0)
    state.save_slot_state("rollout", "k2", {"cursor": 9}, revision=1)
    state.save_slot_state("select", "k3", {"mode": "ucb"}, revision=0)

    assert state.load_slot_state("rollout", revision=0) == {"cursor": 4}
    assert state.load_slot_state("rollout", revision=1) == {"cursor": 9}
    assert state.load_slot_state("select", revision=0) == {"mode": "ucb"}

    # Reconstruct a brand-new RunState over the same Archive/Journal to simulate --resume.
    reopened_archive = Archive(run_dir, archive.run_id)
    reopened_state = RunState(
        archive=reopened_archive,
        journal=Journal(reopened_archive),
        snapshots=SnapshotStore(run_dir, FileRules(lambda _: True, "test"), run_id=reopened_archive.run_id),
        scope=scope,
    )
    assert reopened_state.records() == state.records()
    assert reopened_state.val_score(root_snap.snapshot_id) == state.val_score(root_snap.snapshot_id)
    assert reopened_state.insights() == state.insights()
    assert reopened_state.load_slot_state("rollout", revision=0) == {"cursor": 4}
    assert reopened_state.load_slot_state("rollout", revision=1) == {"cursor": 9}
    assert reopened_state.load_slot_state("select", revision=0) == {"mode": "ucb"}
    assert reopened_state.seen_diff_fingerprints() == frozenset({"fp-resume"})
    assert reopened_state.view(root_snap.snapshot_id).files["prompts/main.md"] == b"hello\n"
    assert reopened_state.top_retained_ids(3) == (root_snap.snapshot_id,)


@pytest.mark.parametrize("forbidden_role", ["diagnose", "optimize", "filter", "rollout", "distiller"])
def test_role_scoped_val_score_forbidden_for_role(tmp_path: Path, forbidden_role: str):
    _, _, _, _, _, state = _setup_state(tmp_path)
    root_id = hashlib.sha256(b"root").hexdigest()
    state.register_root(root_id)
    val_row = ValScore(
        snapshot_id=root_id,
        evaluation_id="eval-val-1",
        conditions_id="cond-1",
        metrics={"score": 0.85},
        per_task_scores={"v1": 1.0},
    )
    state.record_val_score("eval-val-1", val_row)
    view = state.view_for(forbidden_role)
    with pytest.raises(StatePermissionError):
        view.val_score(root_id)


@pytest.mark.parametrize(
    "json_payload",
    ['{"key": "value"}', "[1, 2, 3]", 'note:\n```json\n{"a": 1}\n```'],
)
def test_insights_reject_json_summary(tmp_path: Path, json_payload: str):
    _, _, _, _, _, state = _setup_state(tmp_path)
    root_id = hashlib.sha256(b"root").hexdigest()
    state.register_root(root_id)
    with pytest.raises(InvalidInsightError):
        state.append_insights(
            f"ins-json-{abs(hash(json_payload))}",
            (Insight(kind="pattern", summary=json_payload, evidence_ids=(root_id,)),),
            writer_allowed=True,
        )
