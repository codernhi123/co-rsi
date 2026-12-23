# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Managed Train probe metering and recovery without a population search."""

from types import SimpleNamespace

import pytest

from corsi.kernel import runtime
from corsi.kernel.dispatch.worker import decode
from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder
from tests.unit_tests.kernel.runtime_scenarios import make_kernel

pytestmark = pytest.mark.replay_e2e


class Interrupted(RuntimeError):
    pass


def interrupt_at(boundary):
    def interrupt(label):
        if label == boundary:
            raise Interrupted(label)

    return interrupt


def candidate_id(kernel):
    return decode(kernel.journal.get("attempt-0:optimize")["value"])["snapshot_id"]


def saved_probe(kernel, candidate, deadline, *, budget_stopped=False):
    (row,) = [
        row
        for row in kernel.archive.query(kind="evaluation_recorded")
        if row["event"]["evaluation_id"].startswith("attempt-0:probe:")
    ]
    event = row["event"]
    key = event["evaluation_id"]
    assert event["attempt_id"] == "attempt-0"
    assert event["snapshot"]["snapshot_id"] == candidate
    plan, *_, record = EvaluationRecorder(kernel.archive).load(key)
    assert plan["run_deadline"] == deadline
    assert plan["split"] == "train"
    assert record["report"]["complete"]
    (item,) = record["report"]["items"]
    saved = kernel.journal.get(key)
    if budget_stopped:
        assert item["scores"] == {"score": 0}
        assert item["score_source"] == "failure"
        assert saved is None
    else:
        assert item["scores"] == {"score": 1}
        assert item["score_source"] == "graded"
        assert saved["status"] == "completed"
    return row, saved


@pytest.mark.parametrize("stop", ["budget_exhausted", "cancelled"])
def test_nested_probe_stop_preserves_usage_without_formal_gate(tmp_path, stop):
    cancelled = False

    def checkpoint(label):
        nonlocal cancelled
        if label == "probe:saved" and stop == "cancelled":
            cancelled = True

    kernel, root = make_kernel(
        tmp_path,
        probe=True,
        token_limit=12 if stop == "budget_exhausted" else 100,
        cancelled=lambda: cancelled,
        checkpoint=checkpoint,
    )
    result = kernel.run(root)
    assert result["reason"] == stop
    assert result["versions"] == [root.snapshot_id]
    assert result["usage"]["known_tokens"] == 15
    assert kernel.meter.summary(purpose="target_usage")["known_tokens"] == 15
    candidate = candidate_id(kernel)
    assert kernel.meter.summary(purpose="target_usage", snapshot_id=candidate)["known_tokens"] == 5
    timing = kernel.journal.get("attempt-0:filter:deadline")
    saved_probe(kernel, candidate, timing["deadline"], budget_stopped=stop == "budget_exhausted")
    assert kernel.archive.get("attempt-0:terminal") is None
    assert kernel.journal.get("call:attempt-0:gate:identity") is None
    assert kernel.archive.query(stage="gate") == []
    expected = ["execute:val", "grade:val", "execute:train", "grade:train", "execute:train"]
    if stop == "cancelled":
        expected.append("grade:train")
    assert (tmp_path / "eval.log").read_text().splitlines() == expected


def test_nested_probe_cannot_refresh_filter_deadline_on_resume(tmp_path, monkeypatch):
    kernel, root = make_kernel(tmp_path, probe=True, checkpoint=interrupt_at("filter:started"))
    with pytest.raises(Interrupted, match="filter:started"):
        kernel.run(root)
    timing = kernel.journal.get("attempt-0:filter:deadline")
    calls = (tmp_path / "eval.log").read_bytes()
    kernel, root = make_kernel(tmp_path, probe=True)
    monkeypatch.setattr(runtime, "time", SimpleNamespace(time=lambda: timing["deadline"] + 0.05))
    result = kernel.run(root)
    assert result["versions"] == [root.snapshot_id]
    assert kernel.archive.get("attempt-0:terminal")["event"]["status"] == "failed"
    assert kernel.journal.get("attempt-0:filter:deadline") == timing
    assert kernel.journal.get("attempt-0:filter:start:1") is None
    assert kernel.journal.get("attempt-0:filter") is None
    assert (tmp_path / "eval.log").read_bytes() == calls
    assert all(":probe:" not in r["event"]["evaluation_id"] for r in kernel.archive.query(kind="evaluation_recorded"))


def test_recover_managed_filter_windows(tmp_path):
    options = dict(probe=True, token_limit=100)
    kernel, root = make_kernel(tmp_path, checkpoint=interrupt_at("optimize:saved"), **options)
    with pytest.raises(Interrupted, match="^optimize:saved$"):
        kernel.run(root)
    windows = (
        ("optimize:saved", "probe:saved", ["execute:train", "grade:train"]),
        ("probe:saved", "filter:committed", []),
        ("filter:committed", "gate:committed", ["execute:val", "grade:val"] * 2),
        ("gate:committed", "promotion:committed", []),
    )
    for before, after, new_target_calls in windows:
        kernel = recover_window(kernel, root, tmp_path, before, after, new_target_calls, options)


def recover_window(kernel, root, tmp_path, before, after, new_target_calls, options):
    journal, archive = kernel.journal, kernel.archive
    candidate = candidate_id(kernel)
    assert kernel.snapshots.load(candidate).parent_id == root.snapshot_id
    assert archive.get("attempt-0:terminal") is None
    prefix = "attempt-0:"
    assert (archive.get(prefix + "optimize:stage-result") is None) == (before == "optimize:saved")
    evaluations = archive.query(kind="evaluation_recorded")
    timing = journal.get(prefix + "filter:deadline")
    filter_done = before in ("filter:committed", "gate:committed")
    assert (archive.get(prefix + "filter:stage-result") is not None) == filter_done
    assert (journal.get(prefix + "filter") is not None) == filter_done
    gate_done = before == "gate:committed"
    assert (archive.get(prefix + "gate:stage-result") is not None) == gate_done
    assert (journal.get("call:attempt-0:gate:identity") is not None) == gate_done
    if before == "probe:saved":
        assert journal.get("call:attempt-0:filter:terminal") is None
        assert journal.get(prefix + "filter:start:0") is not None
    if before == "optimize:saved":
        assert timing is None
        assert journal.get("call:attempt-0:filter:identity") is None
        assert all(":probe:" not in row["event"]["evaluation_id"] for row in evaluations)
    else:
        probe = saved_probe(kernel, candidate, timing["deadline"])
    keys = [f"call:{prefix}{stage}:identity" for stage in ("select", "rollout", "diagnose", "optimize")] + [
        prefix + "optimize",
        prefix + "optimize:start:0",
        prefix + "optimize:execution:0",
    ]
    if timing is not None:
        keys.extend([prefix + "filter:deadline", "call:attempt-0:filter:identity", prefix + "filter:start:0"])
    if gate_done:
        keys.extend(["call:attempt-0:gate:identity", prefix + "gate:start:0", prefix + "gate:execution:0"])
    saved = {key: journal.get(key) for key in keys}
    assert all(value is not None for value in saved.values())
    log = tmp_path / "eval.log"
    calls = log.read_text().splitlines()
    operators = (tmp_path / "ops.log").read_text().splitlines()

    kernel, root = make_kernel(tmp_path, checkpoint=interrupt_at(after), **options)
    with pytest.raises(Interrupted, match=f"^{after}$"):
        kernel.run(root)
    journal = kernel.journal
    assert {key: journal.get(key) for key in keys} == saved
    assert kernel.snapshots.load(candidate).parent_id == root.snapshot_id
    recovered = saved_probe(kernel, candidate, journal.get(prefix + "filter:deadline")["deadline"])
    if timing is not None:
        assert recovered == probe
    new_operators = {
        "optimize:saved": ["filter"],
        "probe:saved": ["filter"],
        "filter:committed": ["gate"],
        "gate:committed": [],
    }
    assert (tmp_path / "ops.log").read_text().splitlines() == operators + new_operators[before]
    assert log.read_text().splitlines() == calls + new_target_calls
    new_evaluations = kernel.archive.query(kind="evaluation_recorded")
    assert new_evaluations[: len(evaluations)] == evaluations
    added = [row["event"] for row in new_evaluations[len(evaluations) :]]
    if before == "optimize:saved":
        assert added == [recovered[0]["event"]]
    elif before == "filter:committed":
        assert [(event["evaluation_id"], event["purpose"], event["snapshot"]["snapshot_id"]) for event in added] == [
            ("attempt-0:parent-val", "val", root.snapshot_id),
            ("attempt-0:candidate-val", "val", candidate),
        ]
    else:
        assert added == []
    if before == "probe:saved":
        first = journal.get(prefix + "filter:execution:0")
        second = journal.get(prefix + "filter:execution:1")
        assert first["reason"] == "scheduler_exited"
        assert second["status"] == "completed"
        assert first["execution_id"] != second["execution_id"]
        assert kernel.meter.summary(purpose="target_usage", snapshot_id=candidate)["known_tokens"] == 5
        assert kernel.meter.summary()["known_tokens"] == 15
    if after == "promotion:committed":
        assert kernel.archive.get("attempt-0:terminal")["event"]["status"] == "promoted"
    else:
        assert kernel.archive.get("attempt-0:terminal") is None
    return kernel
