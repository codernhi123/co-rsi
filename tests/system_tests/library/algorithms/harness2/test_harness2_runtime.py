# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""System tests for Harness^2 parallel/sequential recursion, library evolution, isolation, and resume."""

from __future__ import annotations

import copy
import json

import pytest

from corsi.checkpoint import branch, catalog
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from corsi.views.reporting import read_report
from tests.system_tests.library.algorithms.harness2.components import (
    GRADE_SECRET,
    TEST_SENTINEL,
    TRAIN_SCORE_MARKER,
    VAL_SENTINEL,
    recipe,
)

pytestmark = [pytest.mark.replay_e2e]


def _requests(tmp_path):
    path = tmp_path / "model.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _assert_zero_orphan_attempts(run_dir, *, allow_failed: bool = True):
    started = set()
    finished = set()
    failed = []
    for line in (run_dir / "archive.jsonl").read_text(encoding="utf-8").splitlines():
        ev = json.loads(line).get("event") or {}
        if ev.get("kind") == "attempt_started":
            started.add(ev.get("attempt_id"))
        elif ev.get("kind") == "attempt_finished":
            finished.add(ev.get("attempt_id"))
            if ev.get("status") == "failed":
                failed.append(ev)
    assert started and started == finished
    if not allow_failed:
        assert failed == []


@pytest.mark.usefixtures("direct_evaluation")
def test_harness2_parallel_library_consolidation_isolation_and_branch(recipe_config, tmp_path):
    cfg = recipe(
        recipe_config,
        tmp_path,
        recursion_mode="parallel",
        k=1,
        max_tasks=2,
        propose_workers=2,
        rollout_workers=1,
    )
    run_dir = tmp_path / "run"
    with create_run(normalize_recipe(cfg, base_dir=tmp_path), run_dir=run_dir) as run:
        result = run.run()
        assert result["reason"] == "stream_finished"
        assert result["completed_tasks"] == 2
        assert result["library_entries"] == {"office": 2}
        assert result["online_adopted_score"] > result["online_base_score"]
        selected = result["selected_version"]
        assert selected is not None

        store = SnapshotStore(run_dir, FileRules(lambda _: True, "harness2-check"))
        files = store.load(selected).files
        prompt_text = files["prompts/system.md"].content.decode("utf-8")
        assert "[CONSOLIDATED]" in prompt_text
        assert "skills/reconcile/SKILL.md" in files

    report = read_report(run_dir)
    eval_scores = {row["evaluation_id"]: row["metrics"]["score"] for row in report["evaluations"]}
    assert eval_scores["baseline"] == pytest.approx(0.314159)
    assert eval_scores["harness2:val:t1:consolidate-n2"] == pytest.approx(1.0)

    # Strict Answer-Free & S-05 isolation: zero Train scores, grade secrets, Val/Test sentinels in ANY LLM request
    all_prompts = json.dumps(_requests(tmp_path))
    assert VAL_SENTINEL not in all_prompts
    assert TEST_SENTINEL not in all_prompts
    assert GRADE_SECRET not in all_prompts
    assert TRAIN_SCORE_MARKER not in all_prompts
    for forbidden_id in ("val-task-1", "val-task-2", "test-task-1"):
        assert forbidden_id not in all_prompts

    # Verify INV/DOM Propose, Composer, Experience Reflector, Scope Rules, and newly created skill in Library reuse
    assert "Your Dimension: INVARIANT" in all_prompts
    assert "Your Dimension: DOMAIN" in all_prompts
    assert "Editable Scope Rules" in all_prompts
    assert "Harness Composer" in all_prompts
    assert "Experience Reflector" in all_prompts
    assert "Base Harness Files" in all_prompts
    assert "Adopted Harness Files" in all_prompts
    assert "Domain Improvement Library" in all_prompts
    assert "multi-step verification tasks" in all_prompts
    assert "#### `skills/reconcile/SKILL.md`" in all_prompts

    # 0-based round-1 / round-2 checkpoints, persisted consolidation before final commit, and zero orphan attempts
    history = catalog.history(run_dir)
    assert [row["completed_round"] for row in history["checkpoints"]] == [1, 2]
    assert (run_dir / "checkpoints" / "round-1.json").is_file()
    assert (run_dir / "checkpoints" / "round-2.json").is_file()
    final_state = json.loads((run_dir / "checkpoints" / "round-2.state.json").read_text(encoding="utf-8"))
    assert final_state["consolidated_snapshot_id"] is not None
    assert len(final_state["libraries"]["office"]) == 2
    assert all(
        eid == "baseline" or eid.startswith("harness2:val:") for eid in final_state["eval_ids"]
    ), f"intermediate Train eval_ids leaked into checkpoint: {final_state['eval_ids']}"
    _assert_zero_orphan_attempts(run_dir)

    # Branch from round:1 with max_attempts=1 must execute exactly 1 additional task (completed_tasks=2)
    branched_dir = tmp_path / "branched"
    branch.create(
        run_dir,
        branched_dir,
        selection=dict(source_run_id=history["source_run_id"], checkpoint_id="round:1"),
        overrides={"loop": {"max_attempts": 1}},
    )
    with resume_run(branched_dir) as branched_run:
        b_res = branched_run.run()
    assert b_res["completed_tasks"] == 2
    assert (branched_dir / "checkpoints" / "round-2.json").is_file()
    _assert_zero_orphan_attempts(branched_dir)


@pytest.mark.usefixtures("direct_evaluation")
def test_harness2_parallel_k2_blind_selection_and_diversity(recipe_config, tmp_path):
    cfg = recipe(
        recipe_config,
        tmp_path,
        recursion_mode="parallel",
        k=2,
        max_tasks=1,
        propose_workers=2,
        rollout_workers=2,
        enable_library=False,
        consolidate_library=False,
    )
    run_dir = tmp_path / "run"
    with create_run(normalize_recipe(cfg, base_dir=tmp_path), run_dir=run_dir) as run:
        res = run.run()
    assert res["reason"] == "stream_finished"
    assert res["completed_tasks"] == 1
    assert res["library_entries"] == {}
    all_prompts = json.dumps(_requests(tmp_path))
    assert "anonymized candidate answers" in all_prompts
    assert "Experience Reflector" not in all_prompts
    state = json.loads((run_dir / "checkpoints" / "round-1.state.json").read_text(encoding="utf-8"))
    assert state["task_records"][0]["diversity"]["n"] == 2
    assert state["task_records"][0]["trivial_selection"] is False
    _assert_zero_orphan_attempts(run_dir)


@pytest.mark.usefixtures("direct_evaluation")
def test_harness2_sequential_k2_validation_retry_and_fallback(recipe_config, tmp_path):
    d_seq = tmp_path / "seq_retry"
    cfg_seq = recipe(
        copy.deepcopy(recipe_config),
        d_seq,
        recursion_mode="sequential",
        k=2,
        max_tasks=1,
        stage_attempts=2,
        enable_library=False,
        consolidate_library=False,
        work_description="FORCE_INV_RETRY_DOM_FALLBACK",
    )
    with create_run(normalize_recipe(cfg_seq, base_dir=d_seq), run_dir=d_seq / "run") as run:
        res = run.run()
    assert res["reason"] == "stream_finished"
    assert res["completed_tasks"] == 1
    prompts_seq = json.dumps(_requests(d_seq))
    assert "composing checkpoint 1 of 2" in prompts_seq
    assert "composing checkpoint 2 of 2" in prompts_seq
    assert "Previous Attempt Rejected by Validator" in prompts_seq
    assert "Previous attempt modified files" in prompts_seq
    assert "Prior Checkpoint Files" in prompts_seq
    assert "**Diff vs `c1`:**" in prompts_seq
    assert "anonymized candidate answers" in prompts_seq
    _assert_zero_orphan_attempts(d_seq / "run")


@pytest.mark.usefixtures("direct_evaluation")
def test_harness2_online_no_entry_ablations_and_mid_round_resume(recipe_config, tmp_path, monkeypatch):
    # 1. Online Train-only run with NO_ENTRY reflection and w/o scoping + w/o composition
    d_on = tmp_path / "online"
    cfg = recipe(
        copy.deepcopy(recipe_config),
        d_on,
        mode="online",
        recursion_mode="parallel",
        k=1,
        max_tasks=1,
        enable_scoping=False,
        enable_composition=False,
        consolidate_library=False,
        work_description="FORCE_NO_ENTRY",
    )
    cfg["evaluation"]["benchmark"]["name"] = "TrainOnlyBenchmark"
    with create_run(normalize_recipe(cfg, base_dir=d_on), run_dir=d_on / "run") as run:
        res = run.run()
    assert res["reason"] == "stream_finished"
    assert res["harness2_mode"] == "online"
    assert res["completed_tasks"] == 1
    assert res["library_entries"] == {}
    assert res["online_base_score"] == pytest.approx(0.314159)
    assert res["online_adopted_score"] > res["online_base_score"]
    prompts_text = json.dumps(_requests(d_on))
    assert "General Harness Editor (Unscoped Mode)" in prompts_text
    assert "Harness Composer" not in prompts_text
    _assert_zero_orphan_attempts(d_on / "run")

    # 2. Mid-round crash & --resume reuses committed calls and target evaluations
    ref_dir = tmp_path / "ref"
    ref_cfg = recipe(
        copy.deepcopy(recipe_config),
        ref_dir,
        recursion_mode="parallel",
        k=1,
        max_tasks=1,
        consolidate_library=False,
    )
    with create_run(normalize_recipe(ref_cfg, base_dir=ref_dir), run_dir=ref_dir / "run") as run:
        ref_res = run.run()
    ref_model_calls = len(_requests(ref_dir))
    ref_target_calls = len((ref_dir / "run" / "target-calls.jsonl").read_text(encoding="utf-8").splitlines())

    res_dir = tmp_path / "res"
    res_cfg = recipe(
        copy.deepcopy(recipe_config),
        res_dir,
        recursion_mode="parallel",
        k=1,
        max_tasks=1,
        consolidate_library=False,
    )
    from corsi.orchestration.runtime import OrchestrationRuntime

    original_evaluate = OrchestrationRuntime.evaluate
    tripped = {"done": False}

    def crash_once(self, key, *args, **kwargs):
        if key == "t0:final:agg1" and not tripped["done"]:
            tripped["done"] = True
            raise RuntimeError("simulated mid-task crash")
        return original_evaluate(self, key, *args, **kwargs)

    monkeypatch.setattr(OrchestrationRuntime, "evaluate", crash_once)
    with pytest.raises(RuntimeError, match="simulated mid-task crash"):
        with create_run(normalize_recipe(res_cfg, base_dir=res_dir), run_dir=res_dir / "run") as run:
            run.run()

    monkeypatch.setattr(OrchestrationRuntime, "evaluate", original_evaluate)
    with resume_run(res_dir / "run") as resumed:
        res_res = resumed.run()

    assert res_res["reason"] == ref_res["reason"]
    assert res_res["completed_tasks"] == ref_res["completed_tasks"]
    assert res_res["library_entries"] == ref_res["library_entries"]
    assert len(_requests(res_dir)) == ref_model_calls
    assert len((res_dir / "run" / "target-calls.jsonl").read_text(encoding="utf-8").splitlines()) == ref_target_calls
    _assert_zero_orphan_attempts(res_dir / "run")

    # 3. Mid-stage crash BEFORE retain_update (during optimize) must resume cleanly through runtime.promote
    mid_dir = tmp_path / "mid_opt"
    mid_cfg = recipe(
        copy.deepcopy(recipe_config),
        mid_dir,
        recursion_mode="parallel",
        k=1,
        max_tasks=1,
        propose_workers=2,
        enable_library=False,
        consolidate_library=False,
    )
    original_call = OrchestrationRuntime.call
    opt_tripped = {"done": False}

    def crash_optimize_once(self, operator, *, key, stage_input, **kwargs):
        if str(key).endswith("agg1-a1:optimize") and not opt_tripped["done"]:
            opt_tripped["done"] = True
            raise RuntimeError("simulated crash before retain_update")
        return original_call(self, operator, key=key, stage_input=stage_input, **kwargs)

    monkeypatch.setattr(OrchestrationRuntime, "call", crash_optimize_once)
    with pytest.raises(RuntimeError, match="simulated crash before retain_update"):
        with create_run(normalize_recipe(mid_cfg, base_dir=mid_dir), run_dir=mid_dir / "run") as run:
            run.run()

    monkeypatch.setattr(OrchestrationRuntime, "call", original_call)
    with resume_run(mid_dir / "run") as resumed_mid:
        mid_res = resumed_mid.run()

    assert mid_res["reason"] == "stream_finished"
    assert mid_res["completed_tasks"] == 1
    assert mid_res["selected_version"] is not None
    _assert_zero_orphan_attempts(mid_dir / "run")
