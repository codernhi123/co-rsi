# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline pair audit through prepared public experiment directories."""

import json

import pytest

from corsi.application.verify_experiment_pair import reference_scores, verify
from corsi.report.publication import metadata
from tests.unit_tests.reports.pair_archive import pair as pair_fixture
from tests.unit_tests.reports.pair_conditions import commit_preparation, config, prepared

__all__ = ["pair_fixture"]

pytestmark = pytest.mark.unit


def test_pair_completion_accepts_public_frozen_evaluation_only(tmp_path, monkeypatch):
    reason, allowed = "budget_exhausted", False
    import corsi.application.verify_experiment_pair as tool

    (tmp_path / "run").mkdir()
    report = dict(
        complete_read=True,
        reason=reason,
        selected_version="v",
        evaluations=[dict(split="test", complete=True, snapshot_id="v")],
    )
    monkeypatch.setattr(tool, "read_report", lambda _: report)
    if allowed:
        assert tool.final_report(tmp_path, True) is report
        report["evaluations"][0]["snapshot_id"] = "other"
        with pytest.raises(ValueError, match="selected-version"):
            tool.final_report(tmp_path, True)
    else:
        with pytest.raises(ValueError, match="complete normally"):
            tool.final_report(tmp_path, True)


def test_common_baseline_pairs_with_every_method(tmp_path):
    method = "ace"
    resources = {"skills/main/SKILL.md": b"Fixed skill"}
    baseline = prepared(tmp_path / "baseline", config(name="baseline"), resources=resources)
    frozen = metadata(baseline)["experiment"]["config"]
    frozen["loop"]["max_attempts"] = 1
    frozen["evolution"] = {"strategy": method}
    candidate = prepared(
        tmp_path / method,
        frozen,
        resources=resources,
        change="ace" if method == "ace" else None,
    )
    proof = verify(baseline, candidate)
    assert proof["passed"] and proof["model_calls"] == 0


def test_common_baseline_ignores_inactive_optimization_settings(pair):
    change = "operators"
    import json

    a, b = pair
    path = b / "reports/experiment.json"
    value = json.loads(path.read_text())
    config = value["experiment"]["config"]
    if change == "worker":
        config["agent"]["worker"]["model_env"] = "ANOTHER_WORKER_MODEL"
    elif change == "search_budget":
        config["loop"]["budget"] = {"token_limit": 123456}
    elif change == "operators":
        config["orchestrator"] = {"operators": {"diagnose": {"use": "raw_passthrough"}}}
    else:
        config["training"] = None
    path.write_text(json.dumps(value))
    assert verify(a, b)["passed"]


def test_common_baseline_preserves_scoring_conditions(pair):
    change = "evaluation"
    import json

    a, b = pair
    path = b / "reports/experiment.json"
    value = json.loads(path.read_text())
    config = value["experiment"]["config"]
    if change == "evaluation":
        config["evaluation"]["repetitions"] += 1
    else:
        config["loop"]["run_seed"] += 1
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError):
        verify(a, b)


@pytest.mark.parametrize("mutation", ["resource", "incomplete"])
def test_pair_rejects_incompatible_or_unfinished_inputs(pair, mutation):
    a, b = pair
    if mutation == "resource":
        (b / "input/source/skills/main/SKILL.md").write_text("Different initial skill")
    elif mutation == "members":
        (b / "run").rename(b / "prior-run")
        counts = metadata(b)["experiment"]["config"]["benchmark"]["config"]["counts"]
        commit_preparation(b, counts, change="members")
    elif mutation in ("model", "transfer"):
        import json

        path = b / "reports/experiment.json"
        value = json.loads(path.read_text())
        if mutation == "model":
            value["experiment"]["config"]["agent"]["target"]["max_tokens"] = 1
        else:
            value["transfer"] = {"from": "/missing/source", "resources": ["prompt"]}
        path.write_text(json.dumps(value))
    with pytest.raises(ValueError):
        verify(a, b, require_complete=mutation == "incomplete")


def test_reference_worker_retains_failed_scores_in_isolated_interpreter(tmp_path):
    package = tmp_path / "flashrsi"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "core.py").write_text("class Trajectory: pass\n")
    raw = tmp_path / "input/dataset/raw"
    raw.mkdir(parents=True)
    for split in ("train", "dev", "test"):
        (raw / f"{split}.jsonl").touch()
    folder = tmp_path / "run/evaluations/one"
    folder.mkdir(parents=True)
    config = {"benchmark": {"use": "searchqa", "variant": "text-em-f1"}}
    scores = {"correct": 0}
    report = {"items": [{"status": "failed", "scores": scores}]}
    record = folder / "1.json"
    record.write_text(json.dumps({"kind": "report", "report": report}))
    assert reference_scores(tmp_path, tmp_path, config) == {
        "independent_score_checks": 0,
        "failures_retained_zero": 1,
    }
    scores["correct"] = 1
    record.write_text(json.dumps({"kind": "report", "report": report}))
    with pytest.raises(ValueError, match="Failed task must retain zero score"):
        reference_scores(tmp_path, tmp_path, config)
