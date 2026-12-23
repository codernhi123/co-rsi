# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise HGM admission and Train evidence through the Recipe CLI."""

import json

import pytest
import yaml

from corsi.cli import main
from corsi.contracts.benchmark import AdapterError
from corsi.report.reporting import read_report
from tests.fixtures.hgm_searchqa_smoke import prepare
from tests.support.hgm_smoke import Target

pytestmark = pytest.mark.replay_e2e


class WrongAnswerTarget(Target):
    def execute(self, snapshot_id, task, *, timeout):
        return dict(status="completed", answer="incorrect", output=None, elapsed=0.0)


class FailingTrainTarget(WrongAnswerTarget):
    def execute(self, snapshot_id, task, *, timeout):
        if task.split == "train":
            raise AdapterError("Train execution failed")
        return super().execute(snapshot_id, task, timeout=timeout)


@pytest.fixture
def run_hgm(tmp_path, capsys):
    recipe = prepare(tmp_path / "prepared")
    directory = tmp_path / "run"

    def run(*, target=None, concurrent=False):
        config = yaml.safe_load(recipe.read_text(encoding="utf-8"))
        if target:
            config["target"]["adapter"] = dict(
                module="tests.system_tests.algorithm.hgm.test_hgm_runtime", name=target
            )
        if concurrent:
            config["loop"].update(
                max_attempts=2, scheduling=dict(quotas=dict(search=dict(frontier=2), compute=dict(slots=2)))
            )
            config["orchestrator"]["config"]["max_task_evals"] = 6
        recipe.write_text(yaml.safe_dump(config), encoding="utf-8")
        code = main(
            [
                "run", "--recipe", str(recipe), "--output", str(directory),
                "--offline", "--audit-final", "--format", "json",
            ]
        )
        output = capsys.readouterr()
        assert output.out, output.err
        return code, json.loads(output.out), read_report(directory)

    return run


def test_concurrent_identical_candidates_only_evaluate_one_snapshot(run_hgm):
    code, result, report = run_hgm(concurrent=True)
    assert code == 0
    accepted, rejected = sorted(
        (row["terminal"]["event"] for row in result["attempts"]),
        key=lambda event: event["status"],
        reverse=True,
    )
    assert accepted["status"] == "search_decided"
    assert rejected["status"] == "rejected_filter"
    assert rejected["reason"] == "duplicate_snapshot"
    assert rejected["candidate"] == accepted["candidate"]
    candidate = result["selected_version"]
    assert candidate == accepted["candidate"]["snapshot_id"]
    candidate_train = [
        row for row in report["evaluations"] if row["split"] == "train" and row["snapshot_id"] == candidate
    ]
    assert len(candidate_train) == 2


@pytest.mark.parametrize("target, has_valid_scores", [("FailingTrainTarget", False), ("WrongAnswerTarget", True)])
def test_selection_distinguishes_missing_scores_from_valid_zero(run_hgm, target, has_valid_scores):
    code, result, report = run_hgm(target=target)
    train = [row for row in report["evaluations"] if row["split"] == "train"]
    assert len(train) == 2
    if has_valid_scores:
        assert code == 0
        assert result["reason"] == "hgm_frontier_exhausted"
        assert result["selected_version"]
        assert result["final_audit"]["complete"]
        assert all(row["metrics"]["correct"] == 0 for row in train)
    else:
        assert code == 1
        assert result["reason"] == "hgm_no_valid_train_scores"
        assert result["selected_version"] is None
        assert result["final_audit"] == dict(status="not_started", reason="evolution_incomplete")
        assert all(row["split"] == "train" for row in report["evaluations"])
