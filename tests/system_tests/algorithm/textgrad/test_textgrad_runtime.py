# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""System tests for TextGrad two-hop backward, Validation Revert, memory, ablations, and resume."""

from __future__ import annotations

import json

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from corsi.report.reporting import read_report
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.system_tests.algorithm.textgrad.components import SEED_PROMPT, recipe

pytestmark = [pytest.mark.replay_e2e]


def _requests(tmp_path):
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
def test_textgrad_two_hop_loop_improves_and_isolates_test(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, max_epochs=1, batch_size=2, steps_per_epoch=2)
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        selected = result["selected_version"]
        assert selected is not None
        assert result["textgrad_validation"] is True
        store = SnapshotStore(directory, FileRules(lambda _: True, "textgrad-check"))
        final_prompt = store.load(selected).files[SEED_PROMPT].content.decode("utf-8")
        assert "TextGrad prompt step=" in final_prompt

    report = read_report(directory)
    assert report["reason"] == "max_epochs"
    eval_scores = {row["evaluation_id"]: row["metrics"]["score"] for row in report["evaluations"]}
    assert eval_scores["baseline"] == pytest.approx(10.0)
    assert eval_scores[report["selected_evaluation"]["evaluation_id"]] > 10.0

    # Strict S-05 isolation: Test is never called or leaked to Worker
    calls = _target_calls(directory)
    assert all(row["split"] in ("train", "val") for row in calls)
    worker_reqs = _requests(tmp_path)
    # 2 steps * (2 Hop1 + 2 Hop2 + 1 TGD) = 10 worker calls
    assert len(worker_reqs) == 10
    dumped = json.dumps(worker_reqs)
    assert "content-test" not in dumped
    assert "val-1" not in dumped


@pytest.mark.usefixtures("direct_evaluation")
def test_textgrad_validation_revert_and_tie_acceptance(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, max_epochs=2, batch_size=2, steps_per_epoch=2)
    config["worker"]["client"]["name"] = "RevertAndTieModel"
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        store = SnapshotStore(directory, FileRules(lambda _: True, "textgrad-check"))
        final_prompt = store.load(result["selected_version"]).files[SEED_PROMPT].content.decode("utf-8")
        assert "VAL=65" in final_prompt

    report = read_report(directory)
    statuses = [attempt["terminal"]["event"]["status"] for attempt in report["attempts"] if attempt.get("terminal")]
    # Step 0: 40 >= 10 (promoted), Step 1: 20 < 40 (rejected_gate -> revert), Step 2: 40 >= 40 (promoted tie), Step 3: 65 >= 40 (promoted)
    assert statuses == ["promoted", "rejected_gate", "promoted", "promoted"]
    # Verify Step 2 started from Step 0 snapshot (reverted Step 1!)
    step0_cand = report["attempts"][0]["terminal"]["event"]["candidate"]["snapshot_id"]
    step2_parent = report["attempts"][2]["terminal"]["event"]["parent"]["snapshot_id"]
    assert step2_parent == step0_cand


@pytest.mark.usefixtures("direct_evaluation")
def test_textgrad_mean_reduction_momentum_gradient_memory_and_constraints(recipe_config, tmp_path):
    config = recipe(
        recipe_config,
        tmp_path,
        max_epochs=1,
        batch_size=2,
        steps_per_epoch=2,
        gradient_reduction="mean",
        momentum_window=2,
        gradient_memory=2,
        constraints=["Keep instructions under 300 words."],
        in_context_examples=["Example: Think carefully before answering."],
    )
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        assert result["selected_version"] is not None

    reqs = _requests(tmp_path)
    # 2 steps * (2 Hop1 + 2 Hop2 + 1 Reduce + 1 TGD) = 12 worker calls
    assert len(reqs) == 12
    tgd_reqs = [m for m in reqs if "<IMPROVED_VARIABLE>" in m[0]["content"]]
    assert len(tgd_reqs) == 2
    # Step 1 TGD prompt should include momentum (<PAST_ITERATIONS>), gradient memory (<PAST_FEEDBACKS>), constraints, examples
    step1_user = tgd_reqs[1][1]["content"]
    assert "<PAST_ITERATIONS>" in step1_user
    assert "<PAST_FEEDBACKS>" in step1_user
    assert "<CONSTRAINTS>" in step1_user
    assert "<EXAMPLES>" in step1_user


@pytest.mark.usefixtures("direct_evaluation")
def test_textgrad_one_hop_online_and_parse_failure_no_change(recipe_config, tmp_path):
    # Case A: 1-hop ablation without validation
    sub_a = tmp_path / "one_hop"
    cfg_a = recipe(
        recipe_config,
        sub_a,
        max_epochs=1,
        batch_size=2,
        steps_per_epoch=1,
        backward_hops=1,
        run_validation=False,
    )
    dir_a = sub_a / "run"
    with create_run(normalize_recipe(cfg_a, base_dir=sub_a), run_dir=dir_a) as run:
        res_a = run.run()
        assert res_a["selected_version"] is not None
        assert res_a["textgrad_validation"] is False
    # 1 step * (2 single-hop + 1 TGD) = 3 worker calls; no val target calls
    assert len(_requests(sub_a)) == 3
    assert all(row["split"] == "train" for row in _target_calls(dir_a))

    # Case B: Parse failure cleanly yields no_change without crashing
    sub_b = tmp_path / "parse_fail"
    cfg_b = recipe(
        recipe_config,
        sub_b,
        max_epochs=1,
        batch_size=1,
        steps_per_epoch=1,
        max_parse_retries=1,
    )
    cfg_b["worker"]["client"]["name"] = "ParseFailureModel"
    dir_b = sub_b / "run"
    with create_run(normalize_recipe(cfg_b, base_dir=sub_b), run_dir=dir_b) as run:
        res_b = run.run()
        assert res_b["selected_version"] is not None
    report_b = read_report(dir_b)
    statuses = [a["terminal"]["event"]["status"] for a in report_b["attempts"] if a.get("terminal")]
    assert statuses == ["no_change"]


@pytest.mark.usefixtures("direct_evaluation")
def test_textgrad_minimize_metric_direction(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, max_epochs=1, batch_size=2, steps_per_epoch=2)
    config["worker"]["client"]["name"] = "MinimizeOfflineModel"
    config["evaluation"]["benchmark"]["name"] = "MinimizeScoreBenchmark"
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        store = SnapshotStore(directory, FileRules(lambda _: True, "textgrad-check"))
        final_prompt = store.load(result["selected_version"]).files[SEED_PROMPT].content.decode("utf-8")
        assert "VAL=5" in final_prompt

    report = read_report(directory)
    statuses = [a["terminal"]["event"]["status"] for a in report["attempts"] if a.get("terminal")]
    # Baseline=10; step 0=5 (better -> promoted), step 1=20 (worse -> rejected_gate)
    assert statuses == ["promoted", "rejected_gate"]


@pytest.mark.usefixtures("direct_evaluation")
def test_textgrad_mid_run_resume_reuses_committed_calls(recipe_config, tmp_path, monkeypatch):
    config = recipe(recipe_config, tmp_path, max_epochs=1, batch_size=2, steps_per_epoch=2)
    directory = tmp_path / "run"
    diagnosed_count = 0

    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        original = run._kernel.checkpoint

        def interrupt(label):
            nonlocal diagnosed_count
            original(label)
            if label == "textgrad:diagnosed":
                diagnosed_count += 1
                # Interrupt mid-step during step 1 (after diagnose committed, before TGD optimize!)
                if diagnosed_count == 2:
                    raise InterruptedError("mid-step-stop")

        monkeypatch.setattr(run._kernel, "checkpoint", interrupt)
        with pytest.raises(InterruptedError, match="mid-step-stop"):
            run.run()

    # Step 0 (5 calls) + Step 1 Diagnose (4 calls) = 9 worker calls before interrupt
    assert len(_requests(tmp_path)) == 9

    with resume_run(directory) as run:
        result = run.run()
        assert result["selected_version"] is not None

    report = read_report(directory)
    assert report["reason"] == "max_epochs"
    # Resume reuses Step 0 + Step 1 Diagnose and runs ONLY Step 1 TGD -> exact 10 worker calls total!
    assert len(_requests(tmp_path)) == 10
    assert report["usage"]["known_calls"] == 10
    assert report["usage"]["known_tokens"] == 10 * 30
    eval_scores = {row["evaluation_id"]: row["metrics"]["score"] for row in report["evaluations"]}
    assert eval_scores[report["selected_evaluation"]["evaluation_id"]] > 10.0


@pytest.mark.usefixtures("direct_evaluation")
def test_textgrad_budget_exhaustion_stops_cleanly(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, max_epochs=2, batch_size=2, steps_per_epoch=2)
    # Each worker call uses 30 tokens; 1 full step = 150 tokens; cap at 160 stops cleanly during step 1
    config["loop"]["budget"]["token_limit"] = 160
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        assert result["selected_version"] is not None
    report = read_report(directory)
    assert report["reason"] == "budget_exhausted"
    assert report["selected_evaluation"] is not None
