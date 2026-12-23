"""System tests for Arbor HTR loop, held-out merge gate, parallelism, ablations, and resume."""

from __future__ import annotations

import json

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from corsi.report.reporting import read_report
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.system_tests.algorithm.arbor.components import recipe

pytestmark = [pytest.mark.usefixtures("direct_evaluation"), pytest.mark.replay_e2e]


def requests(tmp_path):
    path = tmp_path / "model.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_arbor_full_htr_loop_merge_gate_rejects_overfit_and_preserves_isolation(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, max_cycles=4)
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        selected = result["selected_version"]
        assert selected is not None
        assert result["reason"] == "coordinator_stop"
        assert result["arbor_merged_nodes"] == 2  # ROOT + node 1.1
        assert result["arbor_pruned_nodes"] >= 1  # pruned overfitting subtree 2 / 2.1

        store = SnapshotStore(directory, FileRules(lambda _: True, "arbor-check"))
        file_state = store.load(selected).files["prompts/system.md"]
        final_prompt = (file_state.content if hasattr(file_state, "content") else file_state).decode("utf-8")
        assert "[GOOD_GENERAL]" in final_prompt
        assert "[OVERFIT_DEV]" not in final_prompt

    report = read_report(directory)
    eval_scores = {row["evaluation_id"]: row["metrics"]["score"] for row in report["evaluations"]}
    assert eval_scores["baseline"] == pytest.approx(0.25)
    assert eval_scores["attempt-1-1:val"] == pytest.approx(0.85)
    assert eval_scores["attempt-2-1:val"] == pytest.approx(0.40)

    # Strict S-05 isolation: no val-2 / test task IDs ever sent to any LLM worker
    all_prompts = json.dumps(requests(tmp_path))
    assert "val-2" not in all_prompts
    assert "test-1" not in all_prompts


def test_arbor_parallel_dispatch_and_needs_retry(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, max_workers=2, max_cycles=2)
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        selected = result["selected_version"]
        assert selected is not None
        store = SnapshotStore(directory, FileRules(lambda _: True, "arbor-check"))
        file_state = store.load(selected).files["prompts/system.md"]
        final_prompt = (file_state.content if hasattr(file_state, "content") else file_state).decode("utf-8")
        assert "[GOOD_GENERAL]" in final_prompt

    report = read_report(directory)
    statuses = {
        a["attempt_id"]: a["terminal"]["event"]["status"]
        for a in report["attempts"]
        if a.get("terminal")
    }
    assert statuses["attempt-1-1"] == "no_change"
    assert statuses["attempt-1-2"] == "updated"


def test_arbor_ablations_flat_and_no_prop(recipe_config, tmp_path):
    # Flat tree (w/o tree) + w/o insight feedback
    cfg = recipe(
        recipe_config,
        tmp_path / "ab",
        max_cycles=1,
        flat_tree_mode=True,
        enable_insight_propagation=False,
    )
    directory = tmp_path / "r"
    with create_run(normalize_recipe(cfg, base_dir=tmp_path / "ab"), run_dir=directory) as run:
        result = run.run()
        assert result["reason"] == "max_cycles"
        assert result["arbor_completed_cycles"] == 1
        assert result["arbor_merged_nodes"] == 2

    reqs = requests(tmp_path / "ab")
    # Ensure propagate_insights LLM call was never made
    assert not any("research insight synthesizer" in m[0]["content"] for m in reqs)


def test_arbor_mid_round_interrupt_and_resume_reuses_calls(recipe_config, tmp_path, monkeypatch):
    config = recipe(recipe_config, tmp_path, max_cycles=2)
    directory = tmp_path / "run"

    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        original = run._kernel.checkpoint

        def interrupt(label):
            original(label)
            if label == "checkpoint:before-commit":
                raise InterruptedError("interrupted before round commit")

        monkeypatch.setattr(run._kernel, "checkpoint", interrupt)
        with pytest.raises(InterruptedError, match="interrupted before round commit"):
            run.run()

    calls_before = len(requests(tmp_path))
    assert calls_before > 0
    target_calls_before = len(
        (directory / "target-calls.jsonl").read_text(encoding="utf-8").splitlines()
    )

    with resume_run(directory) as run:
        result = run.run()
        assert result["selected_version"] is not None
        assert result["reason"] in ("coordinator_stop", "max_cycles")

    # Resumed Round 1 reuses all already-committed calls & evaluations; only Round 2 executes new calls
    calls_after = len(requests(tmp_path))
    target_calls_after = len(
        (directory / "target-calls.jsonl").read_text(encoding="utf-8").splitlines()
    )
    # Round 1 had: 1 plan + 1 optimize + 1 distill + 2 propagate + 1 decide = 6 calls
    # Round 2 adds: 1 plan + 1 optimize + 1 distill + 2 propagate + 1 decide = 6 calls
    assert calls_before == 6
    assert calls_after == 12
    # Round 1 target calls: root train (2) + root val (2) + r1 train (2) + r1 val (2) = 8
    # Round 2 adds: r2 train (2) + r2 val (2) = 4 -> total 12 (zero re-execution of Round 1!)
    assert target_calls_before == 8
    assert target_calls_after == 12
