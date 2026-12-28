# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Paired reward diagnostics for frozen assessments."""

import json
import sys

import pytest

from corsi.adapters.benchmark.judge.quality import diagnose, main


def pair(i, a, b, task="t"):
    return dict(task_id=task, candidate_id=str(i), reference=a, reward=b)


def test_tied_ranks_and_same_task_only():
    rows = [pair(0, 0, 1), pair(1, 0.5, 0), pair(2, 1, 1)]
    report = diagnose(rows)
    assert report["spearman"] == pytest.approx(0)
    assert report["within_task"] == dict(comparable=3, correct=1, tied=1, reversed=1,
                                         discriminability=2/3, correct_fraction=1/3, decided_accuracy=0.5)
    assert report["mae"] == 0.5
    assert report["full_retention"] == 1
    assert report["disagreements"] == [dict(rows[0], kind="false_full")]
    assert diagnose(rows + [pair(0, 0.4, 0.2, "other")])["within_task"] == report["within_task"]
    assert diagnose([pair(0, 0, 0), pair(1, 0, 1)])["within_task"]["comparable"] == 0


def test_performance_includes_missing_but_alignment_excludes_it():
    rows = [pair(1, 0, 1), pair(2, 1, 1), dict(task_id="t", candidate_id="3", status="missing"),
            dict(task_id="t", candidate_id="4", status="unavailable")]
    report = diagnose(rows)
    assert report["coverage"] == 0.75
    assert report["delivery_rate"] == 2/3
    assert report["reference"]["pass_rate"] == 1/3
    assert report["reward"] == dict(mean=2/3, pass_rate=2/3, full=2, saturation=1, distinct=1)
    assert report["spearman"] is None
    assert report["within_task"]["decided_accuracy"] is None
    assert report["mae"] == 0.5
    assert diagnose([])["reference"]["mean"] is None
    assert diagnose([])["full_retention"] is None
    assert diagnose([pair(1, 1, 0)])["missed_full"] == 1


@pytest.mark.parametrize("bad", [None, True, -0.1, 1.01, "1", float("nan"), float("inf")])
def test_invalid_score(bad):
    with pytest.raises(ValueError):
        diagnose([pair(1, bad, 0)])


@pytest.mark.parametrize(
    "rows",
    [
        [pair(1, 1, 1), pair(1, 1, 1)],
        [dict(pair(1, 1, 1), status="missing")],
        [dict(pair(1, 1, 1), status="error")],
        [dict(pair(1, 1, 1), task_id="")],
        [None],
    ],
)
def test_invalid_observations(rows):
    with pytest.raises(ValueError):
        diagnose(rows)


def test_cli(tmp_path, monkeypatch, capsys):
    path = tmp_path / "sample.jsonl"
    path.write_text("\n".join(json.dumps(pair(i, i, 1-i)) for i in (0, 1)))
    monkeypatch.setattr(sys, "argv", ["quality", str(path)])
    main()
    assert json.loads(capsys.readouterr().out)["spearman"] == pytest.approx(-1)
