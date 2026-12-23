# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""System tests for DarwinX population selection, recombination, anti-cheat, parallelism, and resume."""

from __future__ import annotations

import copy
import json

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from corsi.report.reporting import read_report
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.system_tests.algorithm.darwinx.components import TEST_SENTINEL, VAL_SENTINEL, recipe

pytestmark = [pytest.mark.replay_e2e]


def requests(tmp_path):
    path = tmp_path / "model.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.mark.usefixtures("direct_evaluation")
def test_darwinx_full_population_qd_recombination_and_s05_isolation(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, total_steps=3, merge_every=2, max_workers=2)
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        selected = result["selected_version"]
        assert selected is not None
        assert result["reason"] == "total_steps"
        assert result["darwinx_merges_completed"] == 1
        assert result["darwinx_archived_nodes"] >= 1

        store = SnapshotStore(directory, FileRules(lambda _: True, "darwinx-check"))
        files = store.load(selected).files
        merged_skill = files.get("skills/merged/SKILL.md")
        assert merged_skill is not None
        text = (merged_skill.content if hasattr(merged_skill, "content") else merged_skill).decode("utf-8")
        assert "[SPEC_A]" in text and "[SPEC_B]" in text

    report = read_report(directory)
    eval_scores = {row["evaluation_id"]: row["metrics"]["score"] for row in report["evaluations"]}
    assert eval_scores["baseline"] == pytest.approx(1.0 / 3.0)
    # Final selected validation score is 1.0 (solved val-1, val-2, val-3 via merged specialists)
    assert max(v for k, v in eval_scores.items() if ":val:" in k) == pytest.approx(1.0)

    # Strict S-05 isolation: no val/test sentinels or held-out task IDs ever sent to any LLM worker
    all_reqs = requests(tmp_path)
    all_prompts = json.dumps(all_reqs)
    assert VAL_SENTINEL not in all_prompts
    assert TEST_SENTINEL not in all_prompts
    assert "val-2" not in all_prompts
    assert "val-3" not in all_prompts
    assert "test-1" not in all_prompts

    # Collective Knowledge puts promoted Specialist A into What Worked Across Population
    assert "### What Worked Across Population" in all_prompts
    # DirectLLMPatch optimizer actually receives Preserve-and-Extend Contract via DiagnosisReport.summary
    opt_prompts = [
        json.dumps(m) for m in all_reqs if "DarwinX harness analyzer" not in m[0]["content"]
    ]
    assert any("Preserve-and-Extend Contract" in p for p in opt_prompts)


@pytest.mark.usefixtures("direct_evaluation")
def test_darwinx_anti_cheat_poisons_tampering_candidate(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, total_steps=2, merge_every=0, max_workers=1)
    (tmp_path / "seed" / "prompts" / "system.md").write_text("Base prompt INJECT_CHEAT.\n", encoding="utf-8")
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        # Step 1 candidate is poisoned; Step 2 selects root (never poisoned) and confirms [SPEC_A].
        assert result["selected_version"] is not None
        assert result["reason"] == "total_steps"
        assert result["darwinx_confirmed_nodes"] == 2
        assert result["darwinx_total_nodes"] >= 3

    all_prompts = json.dumps(requests(tmp_path))
    assert "Regressions, Rejections & Anti-Patterns" in all_prompts
    assert "poisoned" in all_prompts
    assert "Parent Node: root" in all_prompts
    assert "Parent Node: node-1" not in all_prompts


@pytest.mark.usefixtures("local_component_checks")
def test_darwinx_parallel_wave_execution(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, total_steps=2, merge_every=0, max_workers=2)
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        assert result["selected_version"] is not None
        assert result["reason"] == "total_steps"
        assert result["darwinx_steps_completed"] == 2
        assert result["darwinx_total_nodes"] >= 3

    # Verify sibling wave branches claimed disjoint target tasks (train-2 vs train-3)
    analyze_users = [
        req[1]["content"] for req in requests(tmp_path) if "DarwinX harness analyzer" in req[0]["content"]
    ]
    assert len(analyze_users) == 2
    claimed_lines = [
        line.strip()
        for text in analyze_users
        for line in text.splitlines()
        if line.startswith("Claimed Target Tasks:")
    ]
    assert len(claimed_lines) == 2
    assert len(set(claimed_lines)) == 2


@pytest.mark.usefixtures("local_component_checks")
def test_darwinx_mid_round_interrupt_and_resume_reuses_calls_and_metering(recipe_config, tmp_path, monkeypatch):
    # Reference uninterrupted run for metering & selected_version parity
    ref_dir = tmp_path / "ref"
    ref_cfg = recipe(copy.deepcopy(recipe_config), ref_dir, total_steps=2, merge_every=0, max_workers=1)
    ref_run_dir = ref_dir / "run"
    with create_run(normalize_recipe(ref_cfg, base_dir=ref_dir), run_dir=ref_run_dir) as run:
        ref_result = run.run()
    ref_report = read_report(ref_run_dir)

    res_base = tmp_path / "resumed"
    config = recipe(copy.deepcopy(recipe_config), res_base, total_steps=2, merge_every=0, max_workers=1)
    directory = res_base / "run"

    with create_run(normalize_recipe(config, base_dir=res_base), run_dir=directory) as run:
        original = run._kernel.checkpoint

        def interrupt(label):
            original(label)
            if label == "checkpoint:before-commit":
                raise InterruptedError("interrupted before round commit")

        monkeypatch.setattr(run._kernel, "checkpoint", interrupt)
        with pytest.raises(InterruptedError, match="interrupted before round commit"):
            run.run()

    llm_calls_before = len(requests(res_base))
    target_calls_before = len((directory / "target-calls.jsonl").read_text(encoding="utf-8").splitlines())
    assert llm_calls_before > 0
    assert target_calls_before > 0

    with resume_run(directory) as run:
        result = run.run()
        assert result["selected_version"] is not None
        assert result["reason"] == "total_steps"

    resumed_report = read_report(directory)
    llm_calls_after = len(requests(res_base))
    target_calls_after = len((directory / "target-calls.jsonl").read_text(encoding="utf-8").splitlines())
    assert llm_calls_before == 3
    assert llm_calls_after == 6
    assert target_calls_before == 11
    assert target_calls_after == 16

    # Metering & outcome parity with uninterrupted run + Train trials survived resume
    assert resumed_report["usage"]["known_calls"] == ref_report["usage"]["known_calls"]
    assert resumed_report["usage"]["known_tokens"] == ref_report["usage"]["known_tokens"]
    assert result["selected_version"] == ref_result["selected_version"]
    analyze_reqs = [
        req[1]["content"] for req in requests(res_base) if "DarwinX harness analyzer" in req[0]["content"]
    ]
    assert len(analyze_reqs) == 2
    assert "public-train-feedback:" in analyze_reqs[1]


@pytest.mark.usefixtures("direct_evaluation")
def test_darwinx_multi_iteration_inner_retry_recovers_from_overfit_guard(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, total_steps=1, max_loop_iters=2, merge_every=0, max_workers=1)
    (tmp_path / "seed" / "prompts" / "system.md").write_text("Base prompt RETRY_OVERFIT.\n", encoding="utf-8")
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        assert result["selected_version"] is not None
        assert result["reason"] == "total_steps"
        # Iter 1 rejected by overfit guard; Iter 2 proposed [SPEC_A] and confirmed!
        assert result["darwinx_confirmed_nodes"] == 2


@pytest.mark.usefixtures("direct_evaluation")
def test_darwinx_budget_exhausted_attempt_limit_evaluation_only_and_minimize_reject(recipe_config, tmp_path):
    # 1. max_attempts=0 -> evaluation_only with zero LLM calls
    sub_zero = tmp_path / "eval_only"
    cfg_zero = recipe(copy.deepcopy(recipe_config), sub_zero, total_steps=2, merge_every=0, max_workers=1)
    cfg_zero["loop"]["max_attempts"] = 0
    with create_run(normalize_recipe(cfg_zero, base_dir=sub_zero), run_dir=sub_zero / "run") as run:
        res_zero = run.run()
        assert res_zero["reason"] == "evaluation_only"
        assert res_zero["selected_version"] is not None
    assert not requests(sub_zero)

    # 2. Tight token_limit -> clean budget_exhausted stop with closed attempts
    sub_budget = tmp_path / "budget"
    cfg_budget = recipe(copy.deepcopy(recipe_config), sub_budget, total_steps=3, merge_every=0, max_workers=1)
    cfg_budget["loop"]["budget"] = {"token_limit": 30}
    dir_budget = sub_budget / "run"
    with create_run(normalize_recipe(cfg_budget, base_dir=sub_budget), run_dir=dir_budget) as run:
        res_budget = run.run()
        assert res_budget["reason"] == "budget_exhausted"
        assert res_budget["selected_version"] is not None
    report_budget = read_report(dir_budget)
    assert report_budget["reason"] == "budget_exhausted"
    assert report_budget["usage"]["known_tokens"] <= 60

    # 3. Tight max_attempts=1 with total_steps=3 -> attempt_limit
    sub_limit = tmp_path / "attempt_limit"
    cfg_limit = recipe(copy.deepcopy(recipe_config), sub_limit, total_steps=3, merge_every=0, max_workers=1)
    cfg_limit["loop"]["max_attempts"] = 1
    with create_run(normalize_recipe(cfg_limit, base_dir=sub_limit), run_dir=sub_limit / "run") as run:
        res_limit = run.run()
        assert res_limit["reason"] == "attempt_limit"
        assert res_limit["darwinx_steps_completed"] == 1

    # 4. Minimize primary metric fails fast with clear error
    sub_min = tmp_path / "minimize"
    cfg_min = recipe(copy.deepcopy(recipe_config), sub_min, total_steps=1, merge_every=0, max_workers=1)
    cfg_min["evaluation"]["benchmark"]["name"] = "MinimizeBenchmark"
    with create_run(normalize_recipe(cfg_min, base_dir=sub_min), run_dir=sub_min / "run") as run:
        with pytest.raises(ValueError, match="maximize"):
            run.run()


@pytest.mark.usefixtures("direct_evaluation")
def test_darwinx_prune_consolidate_and_llm_first_parent_selection(recipe_config, tmp_path):
    config = recipe(
        recipe_config,
        tmp_path,
        total_steps=3,
        merge_every=0,
        max_workers=1,
        parent_strategy="llm_first",
        consolidate_enabled=True,
        consolidate_force_k=1,
        consolidate_min_lineage=1,
        consolidate_rate=0.0,
        consolidate_rate_late=0.0,
        prune_enabled=True,
        prune_rate=0.9,
        prune_min_lineage=2,
    )
    (tmp_path / "seed" / "prompts" / "system.md").write_text("Base prompt VERBOSE_A.\n", encoding="utf-8")
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        assert result["reason"] == "total_steps"
        assert result["selected_version"] is not None
        assert result["darwinx_confirmed_nodes"] >= 3

        store = SnapshotStore(directory, FileRules(lambda _: True, "darwinx-check"))
        files = store.load(result["selected_version"]).files
        spec_a = files.get("skills/spec_a/SKILL.md")
        assert spec_a is not None
        text = (spec_a.content if hasattr(spec_a, "content") else spec_a).decode("utf-8")
        assert "[SPEC_A]" in text
        # Verbose rules were consolidated away
        assert "Verbose rule 1" not in text

    all_reqs = requests(tmp_path)
    all_prompts = json.dumps(all_reqs)
    assert "DarwinX parent selector" in all_prompts
    assert "DarwinX CONSOLIDATE analyzer" in all_prompts
    assert "DarwinX PRUNE analyzer" in all_prompts
    assert "Accumulated Diff Since Root" in all_prompts
