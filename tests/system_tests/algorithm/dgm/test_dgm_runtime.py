# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""System tests for DGM open-ended archive, staged Train evaluation, Val selection and resume."""

import json

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from corsi.report.reporting import read_report
from corsi.substrate.metering.llm_meter import UsageRecorder
from tests.system_tests.algorithm.dgm.components import recipe, self_referential_recipe

pytestmark = [pytest.mark.usefixtures("direct_evaluation"), pytest.mark.replay_e2e]


def _model_requests(tmp_path):
    return [json.loads(line) for line in (tmp_path / "model.jsonl").read_text().splitlines()]


def test_dgm_staged_evaluation_archive_and_val_selection(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path)
    config["evaluation"]["benchmark"]["name"] = "StagedScoreBenchmark"
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        gen1 = run._kernel.journal.get("dgm:gen:1:state")
        assert len(gen1["archive"]) == 3  # root + V1 + V2
        # Root had at least one child in gen0; V1 or root gained child in gen1
        assert sum(node["children_count"] for node in gen1["archive"]) == 2
        v2_snapshot = gen1["archive"][2]["snapshot_id"]
        assert result["selected_version"] == v2_snapshot

    report = read_report(directory)
    eval_ids = {row["evaluation_id"] for row in report["evaluations"]}
    # V1 (0.6 >= 0.5) triggers medium but not full (< 0.75); V2 (1.0 >= 0.75) triggers small + medium + full
    assert "attempt-0-0:train:small" in eval_ids
    assert "attempt-0-0:train:medium" in eval_ids
    assert "attempt-0-0:train:full" not in eval_ids
    assert "attempt-1-0:train:small" in eval_ids
    assert "attempt-1-0:train:medium" in eval_ids
    assert "attempt-1-0:train:full" in eval_ids
    # Test split is never leaked into model diagnosis requests
    assert '"split": "test"' not in json.dumps(_model_requests(tmp_path))


def test_dgm_keep_better_filters_worse_candidates(recipe_config, tmp_path):
    config = recipe(
        recipe_config,
        tmp_path,
        max_generation=1,
        update_archive="keep_better",
        eval_noise=0.0,
    )
    config["evaluation"]["benchmark"]["name"] = "StagedScoreBenchmark"
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        gen0 = run._kernel.journal.get("dgm:gen:0:state")
        # V1 (0.6) >= initial (0.2), so it is admitted
        assert len(gen0["archive"]) == 2
        assert result["selected_version"] == gen0["archive"][1]["snapshot_id"]


def test_dgm_resume_reuses_completed_generation_and_calls(recipe_config, tmp_path, monkeypatch):
    config = recipe(recipe_config, tmp_path, max_generation=2)
    config["evaluation"]["benchmark"]["name"] = "StagedScoreBenchmark"
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        original = run._kernel.checkpoint

        def interrupt(label):
            original(label)
            if label == "dgm:generation-committed":
                raise InterruptedError(label)

        monkeypatch.setattr(run._kernel, "checkpoint", interrupt)
        with pytest.raises(InterruptedError):
            run.run()

    calls_before_resume = len(_model_requests(tmp_path))
    assert calls_before_resume == 2  # gen0 diagnose + gen0 optimize

    with resume_run(directory) as run:
        result = run.run()
        gen1 = run._kernel.journal.get("dgm:gen:1:state")
        assert result["selected_version"] == gen1["archive"][2]["snapshot_id"]

    # Only gen1 diagnose + gen1 optimize are newly invoked; gen0 calls are never repeated
    assert len(_model_requests(tmp_path)) == 4


def test_dgm_self_referential_worker_attribution_and_broken_parent_recovery(recipe_config, tmp_path):
    config = self_referential_recipe(
        recipe_config,
        tmp_path,
        max_generation=2,
        choose_method="best",
    )
    config["evaluation"]["benchmark"]["name"] = "StagedScoreBenchmark"
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        gen0 = run._kernel.journal.get("dgm:gen:0:state")
        gen1 = run._kernel.journal.get("dgm:gen:1:state")
        root_id = gen0["archive"][0]["snapshot_id"]
        v1_id = gen0["archive"][1]["snapshot_id"]
        # Gen 1 selected v1 (0.6 > 0.2), which broke coding_agent.py -> marked invalid and run recovered!
        v1_in_gen1 = next(node for node in gen1["archive"] if node["snapshot_id"] == v1_id)
        assert v1_in_gen1["valid_parent"] is False
        assert result["selected_version"] == v1_id

        facts = UsageRecorder(run._kernel.archive).facts()
        worker_facts = [
            f for f in facts if f.get("context", {}).get("worker_snapshot_id") is not None
        ]
        assert {f["context"]["worker_snapshot_id"] for f in worker_facts} == {root_id, v1_id}

    calls = [json.loads(line) for line in (tmp_path / "model.jsonl").read_text().splitlines()]
    edit_calls = [row for row in calls if isinstance(row, dict) and row.get("operation") == "edit"]
    assert [row["worker_snapshot_id"] for row in edit_calls] == [root_id, v1_id]
    assert all(row["has_source_files"] and row["worker_entry"] == "coding_agent.py" for row in edit_calls)
    report = read_report(directory)
    statuses = [row["terminal"]["event"]["status"] for row in report["attempts"]]
    assert statuses == ["updated", "failed"]
