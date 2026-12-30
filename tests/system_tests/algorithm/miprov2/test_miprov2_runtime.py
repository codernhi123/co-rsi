# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""System tests for MIPROv2 three-stage Bayesian prompt & demo optimization and resume."""

from __future__ import annotations

import json

import pytest

from corsi.algorithm.miprov2.config import DEFAULT_DEMO_START_MARKER
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from corsi.report.reporting import read_report
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.system_tests.algorithm.miprov2.components import SEED_PROMPT, recipe

pytestmark = [pytest.mark.replay_e2e]


def _worker_requests(tmp_path):
    path = tmp_path / "model.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _target_calls(directory):
    path = directory / "target-calls.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.mark.usefixtures("direct_evaluation")
def test_miprov2_minibatch_joint_search_improves_and_isolates_test(recipe_config, tmp_path):
    config = recipe(
        recipe_config,
        tmp_path,
        num_instruct_candidates=3,
        num_fewshot_candidates=3,
        num_trials=4,
        minibatch=True,
        minibatch_size=2,
        minibatch_full_eval_steps=2,
    )
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        selected = result["selected_version"]
        assert selected is not None
        assert result["miprov2_trials_completed"] == 4
        store = SnapshotStore(directory, FileRules(lambda _: True, "miprov2-check"))
        final_prompt = store.load(selected).files[SEED_PROMPT].content.decode("utf-8")
        assert "INST_SCORE=" in final_prompt

    report = read_report(directory)
    assert report["reason"] == "max_trials"
    eval_scores = {row["evaluation_id"]: row["metrics"]["score"] for row in report["evaluations"]}
    assert eval_scores["baseline"] == pytest.approx(20.0)
    selected_eval_id = report["selected_evaluation"]["evaluation_id"]
    assert eval_scores[selected_eval_id] > 20.0

    # Strict S-05 isolation: Test is never called; Val/Test prompts never enter Worker.
    calls = _target_calls(directory)
    assert all(row["split"] in ("train", "val") for row in calls)
    worker_reqs = _worker_requests(tmp_path)
    # 2 dataset obs + 1 obs summary + 1 program summary + 2 instruction proposals = 6 worker calls.
    assert len(worker_reqs) == 6
    dumped = json.dumps(worker_reqs)
    assert "content-test" not in dumped
    assert "val-1" not in dumped


@pytest.mark.usefixtures("direct_evaluation")
def test_miprov2_full_val_mode_selects_best_combination(recipe_config, tmp_path):
    config = recipe(
        recipe_config,
        tmp_path,
        num_instruct_candidates=3,
        num_fewshot_candidates=3,
        num_trials=4,
        minibatch=False,
        data_aware_proposer=False,
        program_aware_proposer=False,
    )
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        assert result["selected_version"] is not None

    report = read_report(directory)
    assert report["reason"] == "max_trials"
    eval_scores = {row["evaluation_id"]: row["metrics"]["score"] for row in report["evaluations"]}
    assert eval_scores[report["selected_evaluation"]["evaluation_id"]] > eval_scores["baseline"]
    # With data_aware=False and program_aware=False, only 2 instruction proposals invoke Worker.
    assert len(_worker_requests(tmp_path)) == 2


@pytest.mark.usefixtures("direct_evaluation")
def test_miprov2_zeroshot_mode_omits_demos_from_prompt(recipe_config, tmp_path):
    config = recipe(
        recipe_config,
        tmp_path,
        max_bootstrapped_demos=0,
        max_labeled_demos=0,
        num_instruct_candidates=3,
        num_trials=3,
        minibatch=False,
    )
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        selected = result["selected_version"]
        assert selected is not None
        store = SnapshotStore(directory, FileRules(lambda _: True, "miprov2-zs"))
        final_prompt = store.load(selected).files[SEED_PROMPT].content.decode("utf-8")
        assert DEFAULT_DEMO_START_MARKER not in final_prompt
        assert "INST_SCORE=80" in final_prompt

    # Step 2 instruction proposal still received bootstrapped in-context demos for grounding.
    reqs = _worker_requests(tmp_path)
    prop_reqs = [m for m in reqs if "Proposed Instruction:" in m[-1]["content"]]
    assert len(prop_reqs) == 2
    assert any("Task Input/Output Demonstrations" in m[-1]["content"] for m in prop_reqs)


@pytest.mark.usefixtures("direct_evaluation")
def test_miprov2_minimize_direction_selects_lowest_score(recipe_config, tmp_path):
    config = recipe(
        recipe_config,
        tmp_path,
        max_bootstrapped_demos=0,
        max_labeled_demos=0,
        num_instruct_candidates=3,
        num_trials=3,
        minibatch=False,
    )
    config["worker"]["client"]["name"] = "MinimizeOfflineModel"
    config["evaluation"]["benchmark"]["name"] = "MinimizeBenchmark"
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        selected = result["selected_version"]
        assert selected is not None
        store = SnapshotStore(directory, FileRules(lambda _: True, "miprov2-min"))
        final_prompt = store.load(selected).files[SEED_PROMPT].content.decode("utf-8")
        assert "INST_SCORE=5" in final_prompt

    report = read_report(directory)
    eval_scores = {row["evaluation_id"]: row["metrics"]["score"] for row in report["evaluations"]}
    assert eval_scores[report["selected_evaluation"]["evaluation_id"]] == pytest.approx(5.0)


@pytest.mark.usefixtures("direct_evaluation")
def test_miprov2_filter_rejection_and_zero_attempts(recipe_config, tmp_path):
    # Case A: Filter rejects all candidates -> cleanly selects baseline root without crash.
    sub_a = tmp_path / "rejected"
    cfg_a = recipe(recipe_config, sub_a, num_trials=2, minibatch=False)
    cfg_a["orchestrator"]["operators"]["filter"] = {
        "module": "tests.system_tests.algorithm.miprov2.components",
        "name": "RejectAllFilter",
        "config": {},
    }
    dir_a = sub_a / "run"
    with create_run(normalize_recipe(cfg_a, base_dir=sub_a), run_dir=dir_a) as run:
        res_a = run.run()
    rep_a = read_report(dir_a)
    assert res_a["selected_version"] == rep_a["root_id"]
    statuses = [a["terminal"]["event"]["status"] for a in rep_a["attempts"] if a.get("terminal")]
    assert "rejected_filter" in statuses

    # Case B: max_attempts == 0 -> skips Step 1-2 and finishes cleanly on baseline.
    sub_b = tmp_path / "zero_attempts"
    cfg_b = recipe(recipe_config, sub_b, num_trials=4)
    cfg_b["loop"]["max_attempts"] = 0
    dir_b = sub_b / "run"
    with create_run(normalize_recipe(cfg_b, base_dir=sub_b), run_dir=dir_b) as run:
        res_b = run.run()
    rep_b = read_report(dir_b)
    assert res_b["selected_version"] == rep_b["root_id"]
    assert rep_b["reason"] == "attempt_limit"
    assert _worker_requests(sub_b) == []


@pytest.mark.usefixtures("direct_evaluation")
def test_miprov2_resume_mid_run_reuses_completed_calls_and_trials(recipe_config, tmp_path, monkeypatch):
    config = recipe(
        recipe_config,
        tmp_path,
        num_instruct_candidates=3,
        num_fewshot_candidates=3,
        num_trials=4,
        minibatch=True,
        minibatch_size=2,
        minibatch_full_eval_steps=2,
    )
    directory = tmp_path / "run"
    committed_trials = 0

    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        original = run._kernel.checkpoint

        def interrupt(label):
            nonlocal committed_trials
            original(label)
            if label == "miprov2:trial-committed":
                committed_trials += 1
                if committed_trials == 2:
                    raise InterruptedError("mid-trial-stop")

        monkeypatch.setattr(run._kernel, "checkpoint", interrupt)
        with pytest.raises(InterruptedError, match="mid-trial-stop"):
            run.run()

    worker_calls_before = len(_worker_requests(tmp_path))
    target_calls_before = len(_target_calls(directory))
    assert worker_calls_before == 6

    with resume_run(directory) as resumed:
        result = resumed.run()
        assert result["selected_version"] is not None
        assert result["miprov2_trials_completed"] == 4

    # Step 2 worker calls and committed Trials 1-2 were durably journaled and never re-executed.
    assert len(_worker_requests(tmp_path)) == worker_calls_before
    # Only Trials 3-4 minibatches (4 calls) + final full Val (2 calls) ran after resume.
    assert len(_target_calls(directory)) <= target_calls_before + 6
    report = read_report(directory)
    assert report["reason"] == "max_trials"
    assert report["usage"]["known_calls"] == 6
    assert report["usage"]["known_tokens"] == 6 * 30
    eval_scores = {row["evaluation_id"]: row["metrics"]["score"] for row in report["evaluations"]}
    assert eval_scores[report["selected_evaluation"]["evaluation_id"]] > eval_scores["baseline"]


@pytest.mark.usefixtures("direct_evaluation")
def test_miprov2_budget_exhaustion_stops_cleanly(recipe_config, tmp_path):
    config = recipe(
        recipe_config,
        tmp_path,
        num_instruct_candidates=3,
        num_fewshot_candidates=3,
        num_trials=4,
    )
    # Each offline worker call uses 30 tokens; cap at 70 stops cleanly during Step 2 proposal.
    config["loop"]["budget"]["token_limit"] = 70
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        assert result["selected_version"] is not None
    report = read_report(directory)
    assert report["reason"] == "budget_exhausted"
    assert report["selected_version"] == report["root_id"]
    assert report["selected_evaluation"]["evaluation_id"] == "baseline"
