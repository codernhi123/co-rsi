# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated experience fallback and timeout recovery contracts."""

import json
import os

import pytest

from tests.unit_tests.orchestration.common.experience.history_pipeline import make

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Managed Kernel requires POSIX")


@pytest.mark.usefixtures("direct_evaluation")
def test_invalid_model_summary_falls_back_without_changing_terminal(tmp_path):
    kernel, root = make(tmp_path, "model", response="x" * 1001, max_attempts=1)
    before_summary = []

    def capture_terminal(boundary):
        if boundary == "experience:before":
            before_summary.append(kernel.archive.get("attempt-0:terminal"))

    kernel.checkpoint = capture_terminal
    kernel.run(root)
    (experience,) = kernel.archive.query(kind="experience_recorded")
    assert experience["event"]["experience"]["summary_source"] == "facts_only_fallback"
    (terminal,) = before_summary
    assert terminal["event"]["status"] == "rejected_gate"
    assert kernel.archive.query(kind="attempt_finished") == [terminal]
    assert len((tmp_path / "summary-model.jsonl").read_text().splitlines()) == 1


class SlowExperience:
    def summarize(self, evidence, ctx):
        import time

        time.sleep(30)


@pytest.mark.parametrize("mode", ["facts", "model"])
def test_timeout_preserves_failed_terminal_and_uses_factual_summary(tmp_path, mode):
    from corsi.kernel.state.experience import recover_history
    from tests.support.operator_pipeline import spec

    kernel, root = make(tmp_path, mode)
    kernel.experience = dict(kernel.experience, operator=spec(__name__, "SlowExperience"), timeout=0.2)
    kernel.journal.event("attempt-0:start", "attempt_started", attempt_id="attempt-0")
    kernel.record_terminal("attempt-0", "failed", "PRIVATE_DIAGNOSTIC", parent=root.snapshot_id)
    recover_history(kernel)
    row = kernel.archive.query(kind="experience_recorded")[0]["event"]["experience"]
    assert row["summary_source"] == "facts_only_fallback" and row["status"] == "failed"
    assert row["evaluations"] == []
    assert "PRIVATE_DIAGNOSTIC" not in json.dumps(row)
    if mode == "model":
        assert kernel.meter.summary(purpose="experience")["unknown_call_counts"] == 1


def _make_child_snapshot(kernel, root):
    from corsi.contracts.models import FileState
    from corsi.substrate.storage.snapshot_store import build_snapshot

    child = build_snapshot({**root.files, "new.py": FileState(b"# candidate\n")}, parent=root)
    kernel.snapshots.save(child)
    kernel.run_state.register_root(root.snapshot_id)
    kernel.run_state.record_scratch(
        "attempt-0:opt",
        child.snapshot_id,
        base_snapshot_id=root.snapshot_id,
        origin_parent_id=root.snapshot_id,
        step_key="attempt-0:opt",
    )
    return child


@pytest.mark.parametrize(
    ("mode", "status", "expected_kind", "response", "expected_text"),
    [
        ("facts", "rejected_gate", "pitfall", None, "train score=0.25"),
        ("facts", "updated", "pattern", None, "train score=0.25"),
        ("model", "rejected_gate", "pitfall", "Prefer smaller prompt edits next round.", "Prefer smaller prompt edits"),
    ],
)
def test_record_terminal_bridges_experience_into_run_state_insights_without_val_leak(
    tmp_path, monkeypatch, mode, status, expected_kind, response, expected_text
):
    from corsi.contracts.models import ExperienceInput
    from corsi.kernel.state import experience as exp_mod
    from corsi.kernel.state.journal import Journal
    from corsi.kernel.state.run_state import RunState
    from corsi.substrate.storage.archive import Archive

    kernel, root = make(tmp_path, mode, response=response or "unused")
    child = _make_child_snapshot(kernel, root)
    kernel.journal.event("attempt-0:start", "attempt_started", attempt_id="attempt-0")
    kernel.record_terminal(
        "attempt-0", status, "round done", parent=root.snapshot_id, candidate=child.snapshot_id
    )
    evidence = ExperienceInput(
        run_id=kernel.archive.run_id,
        attempt_id="attempt-0",
        tasks=(),
        parent_id=root.snapshot_id,
        candidate_id=child.snapshot_id,
        status=status,
        changes=(),
        evaluations=(
            dict(
                evaluation_id="attempt-0:train",
                split="train",
                metrics={"score": 0.25},
                complete=True,
                coverage=1.0,
                conditions_id="c-train",
            ),
            dict(
                evaluation_id="attempt-0:candidate-val",
                split="val",
                metrics={"score": 0.9876},
                complete=True,
                coverage=1.0,
                conditions_id="c-val",
            ),
        ),
    )
    monkeypatch.setattr(exp_mod, "evidence_for", lambda *args, **kwargs: evidence)

    exp_mod.recover_history(kernel)
    exp_mod.recover_history(kernel)

    insights = kernel.run_state.view_for("diagnose").insights()
    assert len(insights) == 1
    item = insights[0]
    assert item.kind == expected_kind
    assert item.evidence_ids == (child.snapshot_id, root.snapshot_id)
    assert "attempt-0" in item.summary and status in item.summary
    assert expected_text in item.summary
    assert "0.9876" not in item.summary
    assert "candidate-val" not in item.summary
    if mode == "facts":
        assert "{" not in item.summary and "}" not in item.summary

    (recorded,) = kernel.archive.query(kind="experience_recorded")
    assert any(
        ev.get("evaluation_id") == "attempt-0:candidate-val" and ev.get("split") == "val"
        for ev in recorded["event"]["experience"]["evaluations"]
    )
    if mode == "model":
        prompt_messages = [json.loads(line) for line in (tmp_path / "summary-model.jsonl").read_text().splitlines()]
        assert len(prompt_messages) == 1
        user_content = prompt_messages[0][-1]["content"]
        payload = json.loads(user_content)
        assert [ev["evaluation_id"] for ev in payload["evaluations"]] == ["attempt-0:train"]
        assert "0.25" in user_content
        assert "candidate-val" not in user_content
        assert "0.9876" not in user_content
        assert '"split": "val"' not in user_content

    reopened_archive = Archive(
        kernel.archive.directory, kernel.archive.run_id, snapshots={kernel.archive.run_id: kernel.snapshots}
    )
    reopened_state = RunState(
        archive=reopened_archive,
        journal=Journal(reopened_archive),
        snapshots=kernel.snapshots,
        scope=kernel.scope,
    )
    assert reopened_state.insights() == insights


@pytest.mark.parametrize(
    ("response", "expected_fragment"),
    [
        ("long-summary " * 60, "..."),
        ('note {"a": 1, "b": 2} should not fail', "attempt-0 (rejected_gate)"),
    ],
)
def test_record_terminal_sanitizes_long_or_json_model_summary_for_run_state(tmp_path, response, expected_fragment):
    from corsi.kernel.state.experience import recover_history

    kernel, root = make(tmp_path, "model", response=response[:900])
    child = _make_child_snapshot(kernel, root)
    kernel.journal.event("attempt-0:start", "attempt_started", attempt_id="attempt-0")
    kernel.record_terminal(
        "attempt-0", "rejected_gate", "round done", parent=root.snapshot_id, candidate=child.snapshot_id
    )

    recover_history(kernel)

    insights = kernel.run_state.view_for("diagnose").insights()
    assert len(insights) == 1
    assert len(insights[0].summary) <= 500
    assert expected_fragment in insights[0].summary
    assert '{"a": 1' not in insights[0].summary
