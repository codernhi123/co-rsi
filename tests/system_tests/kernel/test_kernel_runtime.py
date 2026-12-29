# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Persistent six-stage execution and recovery after real process crashes."""

import pytest

from tests.unit_tests.kernel.runtime_scenarios import make_kernel

pytestmark = pytest.mark.replay_e2e


def test_complete_run_is_idempotent_and_explicit_audit(tmp_path):
    kernel, root = make_kernel(tmp_path)
    result = kernel.run(root)
    assert result["reason"] == "attempt_limit" and len(result["versions"]) == 2
    ops = (tmp_path / "ops.log").read_text().splitlines()
    assert ops == ["select", "rollout", "diagnose", "optimize", "filter", "gate"]
    calls = kernel.archive.query(attempt_id="attempt-0", kind="call_result")
    assert [(r["event"].get("metadata") or {}).get("stage") for r in calls] == ops
    for record in calls:
        event = record["event"]
        stage = (event.get("metadata") or {})["stage"]
        saved = kernel.archive.get(f"runtime:call:attempt-0:{stage}:terminal")
        assert saved is not None
        assert saved["event"]["artifacts"][0] in event["artifacts"]
        assert event["status"] == "completed"
    history = kernel.archive.history()
    assert kernel.run(root) == result
    assert kernel.archive.history() == history
    assert "test" not in (tmp_path / "eval.log").read_text()
    selected = result["versions"][-1]
    assert kernel.snapshots.load(selected).parent_id == root.snapshot_id
    report = kernel.audit(selected)
    assert report["complete"] and report["split"] == "test"
    assert report["snapshot_id"] == selected
    calls = (tmp_path / "eval.log").read_bytes()
    assert calls.splitlines().count(b"execute:test") == 1
    assert kernel.audit(selected) == report
    assert kernel.run(root) == result
    assert (tmp_path / "eval.log").read_bytes() == calls
    assert (tmp_path / "ops.log").read_text().splitlines() == ops


@pytest.mark.parametrize(
    "mode,status",
    [
        ("reject", "rejected_filter"),
        ("no_change", "no_change"),
        ("scope", "failed"),
        ("retry", "failed"),
    ],
)
@pytest.mark.usefixtures("direct_evaluation")
def test_local_termination_and_finite_retry(tmp_path, mode, status):
    kernel, root = make_kernel(tmp_path, mode=mode, max_attempts=2)
    result = kernel.run(root)
    assert result["versions"] == [root.snapshot_id]
    for index in range(2):
        assert kernel.archive.get(f"attempt-{index}:terminal")["event"]["status"] == status
    calls = (tmp_path / "ops.log").read_text().splitlines()
    assert calls.count("diagnose") == (6 if mode == "retry" else 2)
    for index in range(2):
        if status == "failed":
            records = kernel.archive.query(attempt_id=f"attempt-{index}", status="failed")
            failure = next(r["event"] for r in records if r["event"]["kind"] == "stage_result")
            assert failure["stage"] == ("diagnose" if mode == "retry" else "optimize")
            assert failure["artifacts"] and failure["reason"]
        elif mode == "reject":
            from corsi.kernel.dispatch.worker import decode

            record = next(
                r
                for r in kernel.archive.query(attempt_id=f"attempt-{index}", kind="call_result")
                if (r["event"].get("metadata") or {}).get("stage") == "filter"
            )
            assert record["event"]["status"] == "completed"
            assert decode(kernel.journal.get(f"call:attempt-{index}:filter:terminal")["value"]).accepted is False


@pytest.mark.usefixtures("direct_evaluation")
def test_promotion_storage_failure_does_not_create_eligible_version(tmp_path, monkeypatch):
    kernel, root = make_kernel(tmp_path)
    append = kernel.archive.append

    def fail(event):
        if event["kind"] == "attempt_finished":
            raise OSError("promotion storage unavailable")
        return append(event)

    monkeypatch.setattr(kernel.archive, "append", fail)
    with pytest.raises(OSError, match="promotion storage"):
        kernel.run(root)
    assert kernel.archive.accepted_versions() == []
    monkeypatch.setattr(kernel.archive, "append", append)
    assert len(kernel.run(root)["versions"]) == 2
    assert (tmp_path / "ops.log").read_text().splitlines().count("gate") == 1
