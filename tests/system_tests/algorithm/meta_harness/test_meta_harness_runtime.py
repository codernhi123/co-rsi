# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""System tests for Meta-Harness experience loop, smoke filter, Val selection and resume."""

import json

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from corsi.report.reporting import read_report
from tests.system_tests.algorithm.meta_harness.components import recipe

pytestmark = [pytest.mark.usefixtures("direct_evaluation"), pytest.mark.replay_e2e]


def _model_requests(tmp_path):
    return [json.loads(line) for line in (tmp_path / "model.jsonl").read_text().splitlines()]


def test_meta_harness_full_loop_pareto_and_val_selection(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, max_iterations=2, candidates_per_iteration=2)
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        assert result["reason"] == "max_iterations"
        search = result["search"]
        assert search["algorithm"] == "meta_harness"
        assert search["completed_iterations"] == 2
        assert search["archive_size"] == 5  # root + 4 evaluated candidates
        # V4 (0.95) is the best candidate on both train and held-out val
        assert result["selected_version"] == search["best_train"]["snapshot_id"]

    report = read_report(directory)
    eval_ids = {row["evaluation_id"] for row in report["evaluations"]}
    assert "mh:baseline:train" in eval_ids
    assert "attempt-1-1:train:full" in eval_ids
    assert "attempt-2-2:train:full" in eval_ids
    assert any(eid.startswith("mh:val:") for eid in eval_ids)
    # Test split is never leaked into proposer requests
    assert '"split": "test"' not in json.dumps(_model_requests(tmp_path))


def test_meta_harness_smoke_test_rejects_empty_candidate(recipe_config, tmp_path):
    config = recipe(
        recipe_config,
        tmp_path,
        max_iterations=1,
        candidates_per_iteration=2,
        smoke_eval_size=2,
        smoke_min_non_empty=1,
    )
    config["worker"]["client"]["name"] = "EmptyFirstModel"
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        assert result["search"]["archive_size"] == 2  # root + slot2 (slot1 rejected by smoke)

    report = read_report(directory)
    eval_ids = {row["evaluation_id"] for row in report["evaluations"]}
    assert "attempt-1-1:train:smoke" in eval_ids
    assert "attempt-1-1:train:full" not in eval_ids
    assert "attempt-1-2:train:smoke" in eval_ids
    assert "attempt-1-2:train:full" in eval_ids


def test_meta_harness_resume_reuses_completed_iteration(recipe_config, tmp_path, monkeypatch):
    config = recipe(recipe_config, tmp_path, max_iterations=2, candidates_per_iteration=1)
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        original = run._kernel.checkpoint

        def interrupt(label):
            original(label)
            if label == "meta_harness:round-committed":
                raise InterruptedError(label)

        monkeypatch.setattr(run._kernel, "checkpoint", interrupt)
        with pytest.raises(InterruptedError):
            run.run()

    calls_before_resume = len(_model_requests(tmp_path))
    assert calls_before_resume == 2  # iter1 diagnose + iter1 optimize

    with resume_run(directory) as run:
        result = run.run()
        assert result["search"]["completed_iterations"] == 2
        assert result["search"]["archive_size"] == 3

    # Only iter2 diagnose + iter2 optimize are newly invoked; iter1 is never repeated
    assert len(_model_requests(tmp_path)) == 4
