# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""System tests for ADAS Meta Agent Search loop, reflection, debug recovery, budget stop, and resume."""

from __future__ import annotations

import json

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from corsi.report.reporting import read_report
from tests.system_tests.algorithm.adas.components import recipe

pytestmark = [pytest.mark.usefixtures("direct_evaluation"), pytest.mark.replay_e2e]


def _model_requests(tmp_path):
    return [json.loads(line) for line in (tmp_path / "model.jsonl").read_text(encoding="utf-8").splitlines()]


def _target_calls(directory):
    path = directory / "target-calls.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_adas_full_loop_reflection_archive_and_val_selection(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, n_generation=2, reflection_rounds=2, debug_max=3)
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        assert result["reason"] == "max_generations"
        search = result["search"]
        assert search["algorithm"] == "adas"
        assert search["completed_generations"] == 2
        assert search["archive_size"] == 3  # initial root + gen1 + gen2
        assert search["best_train"]["score"] == pytest.approx(0.95)
        assert "95% Bootstrap Confidence Interval:" in search["best_train"]["fitness"]
        assert result["selected_version"] == search["best_train"]["snapshot_id"]

    # 2 generations * (1 initial propose + 2 self-reflection turns) = 6 managed worker calls
    requests = _model_requests(tmp_path)
    assert len(requests) == 6
    # Gen 2's initial prompt includes Gen 1's archived entry and Bootstrap CI fitness
    assert "Structured Verifier Gen 1" in requests[3][1]["content"]
    assert "95% Bootstrap Confidence Interval:" in requests[3][1]["content"]
    # S-05 isolation: Train example reaches Meta Agent; Val and Test sentinels never leak
    dumped_requests = json.dumps(requests)
    assert "TRAIN_PUBLIC_EXAMPLE" in dumped_requests
    assert "VAL_SENTINEL_NEVER_LEAK" not in dumped_requests
    assert "TEST_SENTINEL_NEVER_LEAK" not in dumped_requests

    report = read_report(directory)
    eval_ids = {row["evaluation_id"] for row in report["evaluations"]}
    assert "adas:baseline:train" in eval_ids
    assert "attempt-1-try-1:train" in eval_ids
    assert "attempt-2-try-1:train" in eval_ids
    assert any(eid.startswith("adas:val:") for eid in eval_ids)


def test_adas_debug_reflection_recovers_from_all_zero_and_no_change(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, n_generation=2, reflection_rounds=0, debug_max=3)
    config["worker"]["client"]["name"] = "DebugRecoveryModel"
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        assert result["reason"] == "max_generations"
        search = result["search"]
        assert search["archive_size"] == 3
        assert search["generation_log"][0]["debug_attempts"] == 2
        assert search["generation_log"][1]["debug_attempts"] == 2
        assert search["best_train"]["score"] == pytest.approx(0.90)
        assert result["selected_version"] == search["best_train"]["snapshot_id"]

    requests = _model_requests(tmp_path)
    # Gen 1: propose + debug; Gen 2: propose + debug = 4 calls
    assert len(requests) == 4
    assert "All 0 / near-zero accuracy" in requests[1][-1]["content"]
    assert "no changes" in requests[3][-1]["content"]


def test_adas_discards_generation_after_debug_max_exhausted(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, n_generation=1, reflection_rounds=0, debug_max=2)
    config["worker"]["client"]["name"] = "AlwaysZeroModel"
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        assert result["reason"] == "max_generations"
        search = result["search"]
        assert search["archive_size"] == 1  # only root retained
        assert search["generation_log"][0]["status"] == "discarded"
        assert search["generation_log"][0]["debug_attempts"] == 2
        assert result["selected_version"] == search["best_train"]["snapshot_id"]


def test_adas_mid_generation_resume_reuses_calls_targets_and_metering(recipe_config, tmp_path, monkeypatch):
    config = recipe(recipe_config, tmp_path, n_generation=2, reflection_rounds=0, debug_max=3)
    config["worker"]["client"]["name"] = "DebugRecoveryModel"
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        original = run._kernel.checkpoint

        def interrupt(label):
            original(label)
            # Interrupt MID-GENERATION right after gen 1 try-1 (all-zero) outcome is saved, before debug try-2!
            if label == "adas:try-recorded":
                raise InterruptedError(label)

        monkeypatch.setattr(run._kernel, "checkpoint", interrupt)
        with pytest.raises(InterruptedError, match="adas:try-recorded"):
            run.run()

    calls_before = len(_model_requests(tmp_path))
    target_calls_before = len(_target_calls(directory))
    assert calls_before == 1  # only gen 1 try-1 propose ran
    assert target_calls_before == 8  # root train (4) + gen 1 try-1 train (4)

    with resume_run(directory) as run:
        result = run.run()
        assert result["reason"] == "max_generations"
        assert result["search"]["completed_generations"] == 2
        assert result["search"]["archive_size"] == 3

    # Exact total without re-running gen 1 try-1:
    # Worker calls: gen1 (try-1 + try-2) + gen2 (try-1 + try-2) = 4
    assert len(_model_requests(tmp_path)) == 4
    # Train target calls: root (4) + gen1 try-1 (4) + gen1 try-2 (4) + gen2 try-2 (4; try-1 was no_change) = 16
    train_calls = [row for row in _target_calls(directory) if row["split"] == "train"]
    assert len(train_calls) == 16
    report = read_report(directory)
    # Persisted usage ledger reflects exact 4 worker calls * 30 tokens = 120 known tokens (zero double-counting)
    assert report["usage"]["known_calls"] == 4
    assert report["usage"]["known_tokens"] == 4 * 30


def test_adas_smoke_and_filter_rejection_trigger_debug_recovery(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, n_generation=2, reflection_rounds=0, debug_max=2, smoke_eval_size=2)
    config["worker"]["client"]["name"] = "SmokeAndFilterRecoveryModel"
    config["orchestrator"]["operators"]["filter"]["config"] = {"required_entries": {"prompts/system.md": True}}
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        assert result["reason"] == "max_generations"
        assert result["search"]["archive_size"] == 3
        assert result["search"]["generation_log"][0]["debug_attempts"] == 2
        assert result["search"]["generation_log"][1]["debug_attempts"] == 2

    requests = _model_requests(tmp_path)
    assert "Smoke test non-empty output count" in requests[1][-1]["content"]
    assert "Filter validation failed" in requests[3][-1]["content"]


def test_adas_attempt_limit_and_evaluation_only(recipe_config, tmp_path):
    # max_attempts == 0 runs evaluation_only on root without invoking Worker
    sub_zero = tmp_path / "eval_only"
    cfg_zero = recipe(recipe_config, sub_zero, n_generation=2, reflection_rounds=0, debug_max=2)
    cfg_zero["loop"]["max_attempts"] = 0
    dir_zero = sub_zero / "run"
    with create_run(normalize_recipe(cfg_zero, base_dir=sub_zero), run_dir=dir_zero) as run:
        result = run.run()
        assert result["reason"] == "evaluation_only"
        assert result["search"]["completed_generations"] == 0
        assert result["selected_version"] is not None
    assert not (sub_zero / "model.jsonl").exists()

    # Binding positive max_attempts stops cleanly at attempt_limit
    sub_cap = tmp_path / "capped"
    cfg_cap = recipe(recipe_config, sub_cap, n_generation=3, reflection_rounds=0, debug_max=2)
    cfg_cap["loop"]["max_attempts"] = 1
    dir_cap = sub_cap / "run"
    with create_run(normalize_recipe(cfg_cap, base_dir=sub_cap), run_dir=dir_cap) as run:
        result = run.run()
        assert result["reason"] == "attempt_limit"
        assert result["search"]["completed_generations"] == 1
        assert result["selected_version"] is not None
    assert len(_model_requests(sub_cap)) == 1


def test_adas_budget_exhaustion_stops_cleanly(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, n_generation=3, reflection_rounds=1, debug_max=2)
    config["loop"]["budget"]["token_limit"] = 45
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        assert result["reason"] == "budget_exhausted"
        assert result["selected_version"] is not None
        assert result["search"]["completed_generations"] < 3
    report = read_report(directory)
    assert report["reason"] == "budget_exhausted"
    assert report["usage"]["known_tokens"] <= 60
