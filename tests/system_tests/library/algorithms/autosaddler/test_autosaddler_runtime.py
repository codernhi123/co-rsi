# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""System tests for AutoSaddler phased patching, reflection, EvoDAG composition, isolation, and resume."""

from __future__ import annotations

import copy
import json

import pytest

from corsi.checkpoint import branch, catalog
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from corsi.views.reporting import read_report
from tests.system_tests.library.algorithms.autosaddler.components import (
    TEST_SENTINEL,
    VAL_SENTINEL,
    TrainOnlyBenchmark,
    recipe,
)

pytestmark = [pytest.mark.replay_e2e]


def _requests(tmp_path):
    path = tmp_path / "model.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.mark.usefixtures("direct_evaluation")
def test_autosaddler_full_phased_loop_reflection_composition_and_s05_isolation(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, max_iterations=3, capability_phase_iterations=1)
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        selected = result["selected_version"]
        assert selected is not None
        assert result["reason"] == "max_iterations"
        assert result["autosaddler_completed_iterations"] == 3
        assert result["autosaddler_development_score"] == pytest.approx(1.0)
        assert result["autosaddler_lessons_recorded"] >= 3

        store = SnapshotStore(directory, FileRules(lambda _: True, "autosaddler-check"))
        files = store.load(selected).files
        tool_text = files["tools/search.py"].content.decode("utf-8")
        prompt_text = files["prompts/system.md"].content.decode("utf-8")
        hook_text = files["hook.json"].content.decode("utf-8")
        assert "[CAP_TOOL]" in tool_text
        assert "[STEER_PROMPT]" in prompt_text
        assert "[STEER_HOOK]" in hook_text

    report = read_report(directory)
    eval_scores = {row["evaluation_id"]: row["metrics"]["score"] for row in report["evaluations"]}
    assert eval_scores["baseline"] == pytest.approx(0.25)
    assert eval_scores["autosaddler:iter-0:val"] == pytest.approx(0.5)
    assert eval_scores["autosaddler:iter-1:val"] == pytest.approx(0.75)
    assert eval_scores["autosaddler:iter-2:val"] == pytest.approx(1.0)

    # Strict S-05 isolation: no val/test sentinels or held-out case IDs ever reach any LLM session
    all_prompts = json.dumps(_requests(tmp_path))
    assert VAL_SENTINEL not in all_prompts
    assert TEST_SENTINEL not in all_prompts
    for forbidden_id in ("val-case-1", "val-case-2", "val-case-3", "val-case-4", "test-case-1", "test-case-2"):
        assert forbidden_id not in all_prompts

    # Verify all three session types ran and real nested Train traces reached the analyst
    assert "# Evolution Session" in all_prompts
    assert "Active Patch Phase: CAPABILITY" in all_prompts
    assert "Active Patch Phase: STEERING" in all_prompts
    assert "# Reflection Session" in all_prompts
    assert "Accumulated Reflection Lessons" in all_prompts
    assert "train-trace:train-case-1" in all_prompts

    # Verify 0-based round checkpoints (round-1..3), persisted final reflection, and zero orphan attempts
    history = catalog.history(directory)
    assert [row["completed_round"] for row in history["checkpoints"]] == [1, 2, 3]
    assert (directory / "checkpoints" / "round-1.json").is_file()
    assert (directory / "checkpoints" / "round-3.json").is_file()
    final_state = json.loads((directory / "checkpoints" / "round-3.state.json").read_text(encoding="utf-8"))
    assert final_state["pending_reflections"] == []
    assert len(final_state["lessons"]) >= 3

    started_ids = set()
    terminal_ids = set()
    for line in (directory / "archive.jsonl").read_text(encoding="utf-8").splitlines():
        ev = json.loads(line).get("event") or {}
        if ev.get("kind") == "attempt_started":
            started_ids.add(ev.get("attempt_id"))
        elif ev.get("kind") == "attempt_finished":
            terminal_ids.add(ev.get("attempt_id"))
    assert started_ids and started_ids == terminal_ids

    # Branch from round:2 with max_attempts=1 must execute 1 full iteration (not exit at 0 rounds!)
    branched_dir = tmp_path / "branched"
    branch.create(
        directory,
        branched_dir,
        selection=dict(source_run_id=history["source_run_id"], checkpoint_id="round:2"),
        overrides={"loop": {"max_attempts": 1}},
    )
    with resume_run(branched_dir) as branched_run:
        b_res = branched_run.run()
    assert b_res["autosaddler_completed_iterations"] == 3
    assert b_res["reason"] in ("max_iterations", "attempt_limit")
    assert (branched_dir / "checkpoints" / "round-3.json").is_file()


@pytest.mark.usefixtures("direct_evaluation")
def test_autosaddler_static_verifiers_reject_steering_py_and_anti_cheating(recipe_config, tmp_path):
    # 1. Anti-cheating rejection
    cfg_cheat = recipe(copy.deepcopy(recipe_config), tmp_path / "cheat", max_iterations=1, capability_phase_iterations=0)
    (tmp_path / "cheat" / "seed" / "prompts" / "system.md").write_text("Base prompt INJECT_CHEAT_CASE.\n", encoding="utf-8")
    with create_run(normalize_recipe(cfg_cheat, base_dir=tmp_path / "cheat"), run_dir=tmp_path / "cheat" / "run") as run:
        result = run.run()
        assert result["reason"] == "max_iterations"
        assert result["autosaddler_selected_candidate"] == "C0"
        assert result["autosaddler_accepted_candidates"] == 1

    # 2. Steering scope violation (.py edited during steering phase) rejected cleanly
    cfg_steer = recipe(
        copy.deepcopy(recipe_config),
        tmp_path / "steer",
        max_iterations=1,
        capability_phase_iterations=0,
        enforce_steering_scope=True,
    )
    (tmp_path / "steer" / "seed" / "prompts" / "system.md").write_text(
        "Base prompt FORCE_STEERING_PY_VIOLATION.\n", encoding="utf-8"
    )
    with create_run(normalize_recipe(cfg_steer, base_dir=tmp_path / "steer"), run_dir=tmp_path / "steer" / "run") as run:
        result = run.run()
        assert result["reason"] == "max_iterations"
        assert result["autosaddler_selected_candidate"] == "C0"
        assert result["autosaddler_accepted_candidates"] == 1


@pytest.mark.usefixtures("direct_evaluation")
def test_autosaddler_max_rollouts_budget_and_evaluation_only(recipe_config, tmp_path):
    # evaluation_only when max_attempts == 0
    cfg_eval_only = recipe(copy.deepcopy(recipe_config), tmp_path / "eval_only", max_iterations=3)
    cfg_eval_only["loop"]["max_attempts"] = 0
    with create_run(
        normalize_recipe(cfg_eval_only, base_dir=tmp_path / "eval_only"),
        run_dir=tmp_path / "eval_only" / "run",
    ) as run:
        result = run.run()
        assert result["reason"] == "evaluation_only"
        assert result["autosaddler_selected_candidate"] == "C0"
        assert result["autosaddler_completed_iterations"] == 0

    # max_rollouts stops after iter 0 (baseline=4 + train_before=2 + train_after=2 + val=4 = 12 >= 10)
    cfg_budget = recipe(copy.deepcopy(recipe_config), tmp_path / "budget", max_iterations=5, max_rollouts=10)
    with create_run(
        normalize_recipe(cfg_budget, base_dir=tmp_path / "budget"),
        run_dir=tmp_path / "budget" / "run",
    ) as run:
        result = run.run()
        assert result["reason"] == "max_rollouts"
        assert result["autosaddler_completed_iterations"] == 1


@pytest.mark.usefixtures("direct_evaluation")
def test_autosaddler_mid_round_interrupt_and_resume_reuses_calls_and_metering(recipe_config, tmp_path, monkeypatch):
    # Reference uninterrupted 2-iteration run
    ref_dir = tmp_path / "ref"
    ref_cfg = recipe(copy.deepcopy(recipe_config), ref_dir, max_iterations=2, capability_phase_iterations=1)
    with create_run(normalize_recipe(ref_cfg, base_dir=ref_dir), run_dir=ref_dir / "run") as run:
        ref_result = run.run()
    ref_model_calls = len(_requests(ref_dir))
    ref_target_calls = len((ref_dir / "run" / "target-calls.jsonl").read_text(encoding="utf-8").splitlines())

    # Interrupted run: crash right after iter-0 train-after evaluation (mid-round before commit_round)
    res_dir = tmp_path / "res"
    res_cfg = recipe(copy.deepcopy(recipe_config), res_dir, max_iterations=2, capability_phase_iterations=1)
    from corsi.orchestration.runtime import OrchestrationRuntime

    original_evaluate = OrchestrationRuntime.evaluate
    tripped = {"done": False}

    def interrupt_after_train_after(self, key, snapshot_id, split, attempt=None, task_ids=None, **options):
        report = original_evaluate(self, key, snapshot_id, split, attempt=attempt, task_ids=task_ids, **options)
        if key == "autosaddler:iter-0:train-after" and not tripped["done"]:
            tripped["done"] = True
            raise RuntimeError("Simulated mid-round crash after iter-0 train-after")
        return report

    monkeypatch.setattr(OrchestrationRuntime, "evaluate", interrupt_after_train_after)
    with pytest.raises(RuntimeError, match="Simulated mid-round crash"):
        with create_run(normalize_recipe(res_cfg, base_dir=res_dir), run_dir=res_dir / "run") as run:
            run.run()

    monkeypatch.setattr(OrchestrationRuntime, "evaluate", original_evaluate)
    with resume_run(res_dir / "run") as resumed:
        res_result = resumed.run()

    assert res_result["selected_version"] == ref_result["selected_version"]
    assert res_result["autosaddler_development_score"] == pytest.approx(ref_result["autosaddler_development_score"])
    assert res_result["autosaddler_completed_iterations"] == ref_result["autosaddler_completed_iterations"]
    # Exact call and evaluation reuse parity: zero duplicate LLM or Target executions on resume!
    assert len(_requests(res_dir)) == ref_model_calls
    assert len((res_dir / "run" / "target-calls.jsonl").read_text(encoding="utf-8").splitlines()) == ref_target_calls


@pytest.mark.usefixtures("direct_evaluation")
def test_autosaddler_never_dev_policy_evolution_failure_and_val_failure_guards(recipe_config, tmp_path, monkeypatch):
    from corsi.contracts.validation import InvalidEvaluationResult
    from corsi.orchestration.runtime import OrchestrationRuntime

    # 1. development_policy="never" on Train-only split (no Val tasks): no RunConflict, selects C1
    never_dir = tmp_path / "never_train_only"
    never_cfg = recipe(
        copy.deepcopy(recipe_config),
        never_dir,
        max_iterations=1,
        capability_phase_iterations=1,
        development_policy="never",
    )
    never_cfg["evaluation"]["benchmark"]["name"] = TrainOnlyBenchmark.__name__
    with create_run(normalize_recipe(never_cfg, base_dir=never_dir), run_dir=never_dir / "run") as run:
        never_res = run.run()
    assert never_res["reason"] == "max_iterations"
    assert never_res["autosaddler_selected_candidate"] == "C1"
    assert never_res["selected_version"] is not None
    never_report = read_report(never_dir / "run")
    assert all(row.get("split") != "val" for row in never_report["evaluations"])

    # 2. Evolution session exhausting retries (FAILURES) does not crash run()
    evo_fail_dir = tmp_path / "FORCE_INVALID_EVOLVE_JSON"
    evo_fail_cfg = recipe(
        copy.deepcopy(recipe_config),
        evo_fail_dir,
        max_iterations=1,
        skip_evolve_when_single_parent=False,
        session_retries=0,
    )
    # Seed C0 first needs a prior train_eval_id? Wait: when single parent has no train_eval_id,
    # skip_evolve falls back unless a second accepted candidate exists. Run 2 iters where iter 0 succeeds
    # and iter 1 hits Evolution failure on C1.
    evo_fail_cfg["orchestrator"]["config"]["max_iterations"] = 2
    evo_fail_cfg["orchestrator"]["config"]["skip_evolve_when_single_parent"] = True
    with create_run(normalize_recipe(evo_fail_cfg, base_dir=evo_fail_dir), run_dir=evo_fail_dir / "run") as run:
        evo_res = run.run()
    assert evo_res["reason"] == "max_iterations"
    assert evo_res["autosaddler_selected_candidate"] == "C1"
    assert evo_res["selected_version"] is not None

    # 3. Validation failure after Train improvement must NOT retain unvalidated C1 into accepted pool
    val_fail_dir = tmp_path / "val_fail"
    val_fail_cfg = recipe(
        copy.deepcopy(recipe_config),
        val_fail_dir,
        max_iterations=1,
        capability_phase_iterations=1,
        development_policy="full_on_accept",
    )
    original_evaluate = OrchestrationRuntime.evaluate

    def fail_iter0_val(self, key, snapshot_id, split, attempt=None, task_ids=None, **options):
        if key == "autosaddler:iter-0:val":
            raise InvalidEvaluationResult("simulated val evaluation failure")
        return original_evaluate(self, key, snapshot_id, split, attempt=attempt, task_ids=task_ids, **options)

    monkeypatch.setattr(OrchestrationRuntime, "evaluate", fail_iter0_val)
    with create_run(normalize_recipe(val_fail_cfg, base_dir=val_fail_dir), run_dir=val_fail_dir / "run") as run:
        vf_res = run.run()
    monkeypatch.setattr(OrchestrationRuntime, "evaluate", original_evaluate)
    assert vf_res["autosaddler_accepted_candidates"] == 1
    assert vf_res["autosaddler_selected_candidate"] == "C0"
