# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""System tests for ModularRSI multi-module evolution, validation gates, integration, and resume."""

from __future__ import annotations

import copy
import json

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from corsi.report.reporting import read_report
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.system_tests.algorithm.modular_rsi.components import recipe

pytestmark = [pytest.mark.usefixtures("direct_evaluation"), pytest.mark.replay_e2e]


def _model_requests(tmp_path):
    path = tmp_path / "model.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_modular_rsi_multi_module_two_lane_gates_integration_and_isolation(recipe_config, tmp_path):
    """Verify full ModularRSI loop: module isolation, 2nd implementer, exec-val repair, integration, S-05 isolation."""
    config = recipe(
        recipe_config,
        tmp_path,
        modules={"agent_loop": ["prompts/**"], "tools": ["tools/**"]},
        enable_cross_module_integration=True,
        enable_function_merge=False,
    )
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        selected = result["selected_version"]
        assert selected is not None
        assert result["reason"] == "modular_evolution_completed"
        assert result["modular_rsi_modules"] == ["agent_loop", "tools"]
        assert result["modular_rsi_promotions"] >= 3

        store = SnapshotStore(directory, FileRules(lambda _: True, "modular-rsi-check"))
        snap = store.load(selected)
        loop_bytes = snap.files["prompts/loop.md"]
        tool_bytes = snap.files["tools/helper.py"]
        loop_text = (loop_bytes.content if hasattr(loop_bytes, "content") else loop_bytes).decode("utf-8")
        tool_text = (tool_bytes.content if hasattr(tool_bytes, "content") else tool_bytes).decode("utf-8")
        assert "LOOP_GUARD" in loop_text
        assert "INTEGRATED_COHERENT" in loop_text
        assert "FLAWED_BUILD" not in loop_text
        assert "TOOL_ROBUST" in tool_text
        assert "CRASH_BUG" not in tool_text
        # Disjoint novelty lane created prompts/checklist.md and rebased cleanly onto incumbent!
        assert "prompts/checklist.md" in snap.files

    report = read_report(directory)
    eval_scores = {row["evaluation_id"]: row["metrics"]["score"] for row in report["evaluations"]}
    assert eval_scores["baseline"] == pytest.approx(0.25)
    assert max(eval_scores.values()) >= 0.85

    # Strict S-05 isolation: no val/test task IDs or sentinels sent to any worker,
    # and Diff Review must be strictly reward-blind (zero raw score leakage!).
    reqs = _model_requests(tmp_path)
    all_text = json.dumps(reqs)
    for forbidden in ("val-1", "val-2", "test-1", "VAL_SENTINEL_NEVER_LEAK", "TEST_SENTINEL_NEVER_LEAK"):
        assert forbidden not in all_text

    review_reqs = [m for m in reqs if "reward-blind code reviewer for ModularRSI" in m[0]["content"]]
    assert review_reqs, "Expected at least one Reward-Blind Diff Review call"
    for msg_pair in review_reqs:
        user_body = msg_pair[1]["content"]
        assert "PASSED (score=" not in user_body
        assert "FAILED (score=" not in user_body
        assert '"score":' not in user_body
        assert "score=" not in user_body


def test_modular_rsi_locked_module_and_function_merge(recipe_config, tmp_path):
    """Verify single-module locked_module mode and Function Merge consolidation."""
    config = recipe(
        recipe_config,
        tmp_path,
        locked_module="agent_loop",
        modules={"agent_loop": ["prompts/loop.md"], "tools": ["tools/helper.py"]},
        max_lanes=1,
        enable_cross_module_integration=False,
        enable_function_merge=True,
    )
    directory = tmp_path / "run_locked"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        selected = result["selected_version"]
        assert selected is not None
        assert result["modular_rsi_modules"] == ["agent_loop"]

        store = SnapshotStore(directory, FileRules(lambda _: True, "modular-rsi-locked"))
        snap = store.load(selected)
        loop_bytes = snap.files["prompts/loop.md"]
        tool_bytes = snap.files["tools/helper.py"]
        loop_text = (loop_bytes.content if hasattr(loop_bytes, "content") else loop_bytes).decode("utf-8")
        tool_text = (tool_bytes.content if hasattr(tool_bytes, "content") else tool_bytes).decode("utf-8")
        assert "LOOP_GUARD" in loop_text
        assert "MERGED_CLEAN" in loop_text
        # Tools module must remain completely untouched
        assert "TOOL_ROBUST" not in tool_text

    # Function Merge analyzer must inspect evolved current_snapshot files (with LOOP_GUARD), not stale baseline
    merge_reqs = [m for m in _model_requests(tmp_path) if "redundancy auditor for ModularRSI" in m[0]["content"]]
    assert len(merge_reqs) == 1
    current_section = merge_reqs[0][1]["content"].split("## Module Diff vs Initial Baseline")[0]
    assert "LOOP_GUARD" in current_section


def test_modular_rsi_mid_round_interrupt_and_resume_reuses_calls(recipe_config, tmp_path, monkeypatch):
    """Interrupt before first round commit, resume, and confirm zero duplicate calls/evaluations."""
    config = recipe(
        recipe_config,
        tmp_path,
        modules={"agent_loop": ["prompts/loop.md"], "tools": ["tools/helper.py"]},
        max_lanes=1,
        enable_cross_module_integration=False,
        enable_function_merge=False,
    )
    directory = tmp_path / "run_resume"

    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        original = run._kernel.checkpoint

        def interrupt(label):
            original(label)
            if label == "checkpoint:before-commit":
                raise InterruptedError("interrupted before modular_rsi round commit")

        monkeypatch.setattr(run._kernel, "checkpoint", interrupt)
        with pytest.raises(InterruptedError, match="interrupted before modular_rsi round commit"):
            run.run()

    calls_before = len(_model_requests(tmp_path))
    assert calls_before > 0
    target_calls_before = len((directory / "target-calls.jsonl").read_text(encoding="utf-8").splitlines())
    assert target_calls_before > 0

    with resume_run(directory) as run:
        result = run.run()
        assert result["selected_version"] is not None
        assert result["reason"] == "modular_evolution_completed"

    # Verify a fresh uninterrupted run produces the exact same total model call count as interrupted+resumed run!
    fresh_dir = tmp_path / "fresh_root"
    fresh_dir.mkdir(parents=True, exist_ok=True)
    fresh_cfg = recipe(
        copy.deepcopy(recipe_config),
        fresh_dir,
        modules={"agent_loop": ["prompts/loop.md"], "tools": ["tools/helper.py"]},
        max_lanes=1,
        enable_cross_module_integration=False,
        enable_function_merge=False,
    )
    with create_run(normalize_recipe(fresh_cfg, base_dir=fresh_dir), run_dir=fresh_dir / "run") as fresh_run:
        fresh_res = fresh_run.run()
        assert fresh_res["reason"] == "modular_evolution_completed"

    resumed_total_calls = len(_model_requests(tmp_path))
    fresh_total_calls = len(_model_requests(fresh_dir))
    assert resumed_total_calls == fresh_total_calls

    resumed_target_calls = len((directory / "target-calls.jsonl").read_text(encoding="utf-8").splitlines())
    fresh_target_calls = len((fresh_dir / "run" / "target-calls.jsonl").read_text(encoding="utf-8").splitlines())
    assert resumed_target_calls == fresh_target_calls

    resumed_report = read_report(directory)
    fresh_report = read_report(fresh_dir / "run")
    assert resumed_report["selected_version"] == fresh_report["selected_version"]
    assert resumed_report["usage"]["known_calls"] == fresh_report["usage"]["known_calls"]
    assert resumed_report["usage"]["known_tokens"] == fresh_report["usage"]["known_tokens"]


def test_modular_rsi_confirm_rollback_recovers_without_snapshot_mismatch(recipe_config, tmp_path):
    """Epoch 0 promotes REGRESS_BAD; epoch 1 paired regression triggers rollback cleanly back to root."""
    config = recipe(
        recipe_config,
        tmp_path,
        locked_module="agent_loop",
        modules={"agent_loop": ["prompts/loop.md"]},
        epochs=2,
        batch_size=3,
        k_rollouts=2,
        max_lanes=1,
        enable_confirm_rollback=True,
        confirm_min_shared=3,
        confirm_margin=0.34,
        enable_cross_module_integration=False,
        enable_function_merge=False,
    )
    config["evaluation"]["benchmark"]["name"] = "ConfirmRollbackBenchmark"
    config["worker"]["client"]["name"] = "ConfirmRollbackModel"
    directory = tmp_path / "run_rollback"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        assert result["reason"] == "modular_evolution_completed"
        assert result["modular_rsi_rollbacks"] == 1
        assert result["selected_version"] is not None
        store = SnapshotStore(directory, FileRules(lambda _: True, "modular-rsi-rollback"))
        snap = store.load(result["selected_version"])
        loop_raw = snap.files["prompts/loop.md"]
        loop_text = (loop_raw.content if hasattr(loop_raw, "content") else loop_raw).decode("utf-8")
        assert "REGRESS_BAD" not in loop_text


def test_modular_rsi_proposal_reject_taboo_and_rebase_conflict(recipe_config, tmp_path):
    """Verify proposal reject (no retry), implementation->taboo exhaustion, and two-lane rebase conflict."""
    # Part 1: proposal reject (no 2nd implementer) + implementation reject exhausting max_impl_retries=2 -> taboo
    sub_taboo = tmp_path / "taboo"
    cfg_taboo = recipe(
        copy.deepcopy(recipe_config),
        sub_taboo,
        locked_module="agent_loop",
        modules={"agent_loop": ["prompts/loop.md"]},
        epochs=1,
        batch_size=2,
        k_rollouts=2,
        max_lanes=2,
        max_impl_retries=2,
        enable_cross_module_integration=False,
        enable_function_merge=False,
    )
    cfg_taboo["worker"]["client"]["name"] = "RejectTabooConflictModel"
    dir_taboo = sub_taboo / "run"
    with create_run(normalize_recipe(cfg_taboo, base_dir=sub_taboo), run_dir=dir_taboo) as run:
        res_taboo = run.run()
        assert res_taboo["reason"] == "modular_evolution_completed"
        assert res_taboo["modular_rsi_promotions"] == 0
    taboo_reqs = _model_requests(sub_taboo)
    # OVERFIT_PROP rejected as proposal -> never sees Second Implementer Brief
    assert not any(
        "OVERFIT_PROP" in m[1]["content"] and "Second Implementer Brief" in m[1]["content"]
        for m in taboo_reqs
    )
    # BAD_IMPL rejected as implementation -> sees Second Implementer Brief once, then stops at max_impl_retries=2
    bad_impl_retries = [
        m for m in taboo_reqs if "BAD_IMPL" in m[1]["content"] and "Second Implementer Brief" in m[1]["content"]
    ]
    assert len(bad_impl_retries) == 1

    # Part 2: two-lane rebase conflict on prompts/loop.md (first promotes, second hits conflict cleanly)
    sub_conf = tmp_path / "conflict"
    cfg_conf = recipe(
        copy.deepcopy(recipe_config),
        sub_conf,
        locked_module="agent_loop",
        modules={"agent_loop": ["prompts/loop.md"]},
        epochs=1,
        batch_size=2,
        k_rollouts=2,
        max_lanes=2,
        enable_cross_module_integration=False,
        enable_function_merge=False,
    )
    (sub_conf / "seed" / "prompts" / "loop.md").write_text(
        "Baseline agent loop instructions.\nCONFLICT_MODE\n",
        encoding="utf-8",
    )
    cfg_conf["worker"]["client"]["name"] = "RejectTabooConflictModel"
    dir_conf = sub_conf / "run"
    with create_run(normalize_recipe(cfg_conf, base_dir=sub_conf), run_dir=dir_conf) as run:
        res_conf = run.run()
        assert res_conf["reason"] == "modular_evolution_completed"
        assert res_conf["modular_rsi_promotions"] == 1


def test_modular_rsi_budget_exhaustion_and_evaluation_only(recipe_config, tmp_path):
    """Verify max_attempts=0 evaluation_only and tight token_limit budget_exhausted clean stop."""
    sub_zero = tmp_path / "eval_only"
    cfg_zero = recipe(
        copy.deepcopy(recipe_config),
        sub_zero,
        locked_module="agent_loop",
        modules={"agent_loop": ["prompts/loop.md"]},
        max_lanes=1,
        enable_cross_module_integration=False,
        enable_function_merge=False,
    )
    cfg_zero["loop"]["max_attempts"] = 0
    dir_zero = sub_zero / "run"
    with create_run(normalize_recipe(cfg_zero, base_dir=sub_zero), run_dir=dir_zero) as run:
        res_zero = run.run()
        assert res_zero["reason"] == "evaluation_only"
        assert res_zero["selected_version"] is not None
    assert not _model_requests(sub_zero)

    sub_budget = tmp_path / "budget"
    cfg_budget = recipe(
        copy.deepcopy(recipe_config),
        sub_budget,
        locked_module="agent_loop",
        modules={"agent_loop": ["prompts/loop.md"]},
        max_lanes=1,
        enable_cross_module_integration=False,
        enable_function_merge=False,
    )
    cfg_budget["loop"]["budget"]["token_limit"] = 45
    dir_budget = sub_budget / "run"
    with create_run(normalize_recipe(cfg_budget, base_dir=sub_budget), run_dir=dir_budget) as run:
        res_budget = run.run()
        assert res_budget["reason"] == "budget_exhausted"
        assert res_budget["selected_version"] is not None
    report = read_report(dir_budget)
    assert report["reason"] == "budget_exhausted"
    assert report["usage"]["known_tokens"] <= 60
