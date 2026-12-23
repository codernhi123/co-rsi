# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""System tests for EvoPrompt DE/GA loops, ablations, parallelism, dedup, budget stop, and resume."""

from __future__ import annotations

import json

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from corsi.report.reporting import read_report
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.system_tests.algorithm.evoprompt.components import SEED_PROMPT, recipe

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
def test_evoprompt_de_full_loop_improves_and_isolates_test(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, evo_mode="de", popsize=4, budget=2, template="v1", donor_random=False)
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        selected = result["selected_version"]
        assert selected is not None
        assert result["evoprompt_mode"] == "de"
        store = SnapshotStore(directory, FileRules(lambda _: True, "evoprompt-check"))
        final_prompt = store.load(selected).files[SEED_PROMPT].content.decode("utf-8")
        assert "DE evolved prompt" in final_prompt

    report = read_report(directory)
    assert report["reason"] == "max_generations"
    eval_scores = {row["evaluation_id"]: row["metrics"]["score"] for row in report["evaluations"]}
    assert eval_scores["baseline"] == pytest.approx(10.0)
    selected_eval_id = report["selected_evaluation"]["evaluation_id"]
    assert eval_scores[selected_eval_id] > 10.0

    # Strict S-05 isolation: Test split is never executed during orchestration or leaked to Worker
    calls = _target_calls(directory)
    assert all(row["split"] in ("train", "val") for row in calls)
    worker_reqs = _requests(tmp_path)
    # 3 init paraphrases + 2 generations * 4 slots = 11 worker calls
    assert len(worker_reqs) == 11
    dumped = json.dumps(worker_reqs)
    assert "content-test" not in dumped
    assert "content-val" not in dumped


@pytest.mark.usefixtures("direct_evaluation")
def test_evoprompt_ga_wheel_and_tour_modes(recipe_config, tmp_path):
    for sel_mode, ga_mode in (("wheel", "topk"), ("tour", "std")):
        sub = tmp_path / f"ga-{sel_mode}-{ga_mode}"
        config = recipe(
            recipe_config,
            sub,
            evo_mode="ga",
            popsize=4,
            budget=2,
            sel_mode=sel_mode,
            ga_mode=ga_mode,
            demo_domain="cls",
        )
        directory = sub / "run"
        with create_run(normalize_recipe(config, base_dir=sub), run_dir=directory) as run:
            result = run.run()
            assert result["evoprompt_mode"] == "ga"
            selected = result["selected_version"]
            store = SnapshotStore(directory, FileRules(lambda _: True, "evoprompt-check"))
            prompt = store.load(selected).files[SEED_PROMPT].content.decode("utf-8")
            assert "GA evolved prompt" in prompt
        report = read_report(directory)
        assert report["reason"] == "max_generations"
        eval_scores = {row["evaluation_id"]: row["metrics"]["score"] for row in report["evaluations"]}
        assert eval_scores[report["selected_evaluation"]["evaluation_id"]] > 10.0


@pytest.mark.usefixtures("direct_evaluation")
def test_evoprompt_de_ablations_v2_v3_and_initial_prompts(recipe_config, tmp_path):
    # v2 with manual initial_prompts and initial_mode=topk (no paraphrasing needed when >= popsize)
    sub_v2 = tmp_path / "de-v2"
    seeds = [
        "Manual A QUALITY=22 VAL=22",
        "Manual B QUALITY=28 VAL=28",
        "Manual C QUALITY=35 VAL=35",
        "Manual D QUALITY=40 VAL=40",
    ]
    cfg_v2 = recipe(
        recipe_config,
        sub_v2,
        evo_mode="de",
        popsize=4,
        budget=1,
        template="v2",
        donor_random=True,
        initial_mode="topk",
        initial_prompts=seeds,
    )
    dir_v2 = sub_v2 / "run"
    with create_run(normalize_recipe(cfg_v2, base_dir=sub_v2), run_dir=dir_v2) as run:
        result = run.run()
        assert result["selected_version"] is not None
    reqs_v2 = _requests(sub_v2)
    # 0 paraphrases (4 seeds + root >= 4 with topk) + 1 gen * 4 DE calls = 4 worker calls
    assert len(reqs_v2) == 4
    assert all("Basic Prompt:" not in req[0]["content"] for req in reqs_v2)

    # v3 (mutate all)
    sub_v3 = tmp_path / "de-v3"
    cfg_v3 = recipe(recipe_config, sub_v3, evo_mode="de", popsize=4, budget=1, template="v3")
    dir_v3 = sub_v3 / "run"
    with create_run(normalize_recipe(cfg_v3, base_dir=sub_v3), run_dir=dir_v3) as run:
        result = run.run()
        store = SnapshotStore(dir_v3, FileRules(lambda _: True, "evoprompt-check"))
        prompt = store.load(result["selected_version"]).files[SEED_PROMPT].content.decode("utf-8")
        assert "DE-v3 prompt" in prompt


@pytest.mark.usefixtures("local_component_checks")
def test_evoprompt_parallel_execution_with_scheduling_quotas(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, evo_mode="de", popsize=4, budget=1, max_workers=2)
    config["loop"]["scheduling"] = {"quotas": {"search": {"frontier": 2}, "compute": {"slots": 2}}}
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        assert result["selected_version"] is not None
    report = read_report(directory)
    assert report["reason"] == "max_generations"
    eval_scores = {row["evaluation_id"]: row["metrics"]["score"] for row in report["evaluations"]}
    assert eval_scores[report["selected_evaluation"]["evaluation_id"]] > 10.0


@pytest.mark.usefixtures("direct_evaluation")
def test_evoprompt_deduplication_and_no_change_avoid_redundant_evals(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, evo_mode="de", popsize=4, budget=1, deduplicate_population=True)
    # Ensure trailing newline in seed prompt file still normalizes cleanly for no_change & dedup
    (tmp_path / "seed" / SEED_PROMPT).write_text("Seed prompt QUALITY=10 VAL=10\n", encoding="utf-8")
    config["worker"]["client"]["name"] = "DuplicateAndNoChangeModel"
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        store = SnapshotStore(directory, FileRules(lambda _: True, "evoprompt-check"))
        prompt = store.load(result["selected_version"]).files[SEED_PROMPT].content.decode("utf-8")
        assert prompt.strip() == "Unique init QUALITY=30 VAL=30"

    report = read_report(directory)
    statuses = [attempt["terminal"]["event"]["status"] for attempt in report["attempts"] if attempt.get("terminal")]
    assert "no_change" in statuses
    assert "rejected_filter" in statuses

    # Train target calls: only root (2 train tasks) + 1 unique init prompt (2 train tasks) = 4 train calls!
    train_calls = [row for row in _target_calls(directory) if row["split"] == "train"]
    assert len(train_calls) == 4


@pytest.mark.usefixtures("direct_evaluation")
def test_evoprompt_bottomk_and_rejected_gate_dedup_never_leak_or_crash(recipe_config, tmp_path):
    # Case A: para_bottomk with manual seeds higher than root must not leak pruned top seeds or crash promote
    sub_bk = tmp_path / "bottomk"
    seeds = [
        "Seed Low QUALITY=5 VAL=5",
        "Seed Mid QUALITY=15 VAL=15",
        "Seed High1 QUALITY=80 VAL=80",
        "Seed High2 QUALITY=95 VAL=95",
    ]
    cfg_bk = recipe(
        recipe_config,
        sub_bk,
        evo_mode="de",
        popsize=4,
        budget=1,
        initial_mode="para_bottomk",
        initial_prompts=seeds,
    )
    dir_bk = sub_bk / "run"
    with create_run(normalize_recipe(cfg_bk, base_dir=sub_bk), run_dir=dir_bk) as run:
        result = run.run()
        assert result["selected_version"] is not None
    report_bk = read_report(dir_bk)
    assert report_bk["reason"] == "max_generations"
    # Pruned top seeds (80, 95) must NOT appear as Donor/Prompt 3 in gen 0 DE requests
    worker_reqs_bk = _requests(sub_bk)
    de_reqs = [req[0]["content"] for req in worker_reqs_bk if "Identify the different parts" in req[0]["content"]]
    assert de_reqs
    assert all("Seed High2 QUALITY=95" not in text for text in de_reqs)

    # Case B: regenerating a previously rejected_gate candidate under deduplicate_population=True succeeds
    sub_rej = tmp_path / "rejected-dedup"
    cfg_rej = recipe(recipe_config, sub_rej, evo_mode="de", popsize=4, budget=1, deduplicate_population=True)
    cfg_rej["worker"]["client"]["name"] = "RejectedDuplicateModel"
    dir_rej = sub_rej / "run"
    with create_run(normalize_recipe(cfg_rej, base_dir=sub_rej), run_dir=dir_rej) as run:
        result = run.run()
        assert result["selected_version"] is not None
    report_rej = read_report(dir_rej)
    assert report_rej["reason"] == "max_generations"
    statuses = [a["terminal"]["event"]["status"] for a in report_rej["attempts"] if a.get("terminal")]
    assert "rejected_gate" in statuses


@pytest.mark.usefixtures("direct_evaluation")
def test_evoprompt_attempt_limit_and_minimize_direction(recipe_config, tmp_path):
    # Binding loop.max_attempts stops cleanly at attempt_limit
    sub_lim = tmp_path / "limit"
    cfg_lim = recipe(recipe_config, sub_lim, evo_mode="de", popsize=4, budget=3)
    cfg_lim["loop"]["max_attempts"] = 5
    dir_lim = sub_lim / "run"
    with create_run(normalize_recipe(cfg_lim, base_dir=sub_lim), run_dir=dir_lim) as run:
        result = run.run()
        assert result["selected_version"] is not None
    report_lim = read_report(dir_lim)
    assert report_lim["reason"] == "attempt_limit"
    assert len(report_lim["attempts"]) == 5

    # Minimize primary metric selects the lowest score candidate
    sub_min = tmp_path / "minimize"
    cfg_min = recipe(
        recipe_config,
        sub_min,
        evo_mode="de",
        popsize=4,
        budget=1,
        initial_mode="topk",
        initial_prompts=[
            "Lower A QUALITY=4 VAL=4",
            "Lower B QUALITY=7 VAL=7",
            "Higher C QUALITY=30 VAL=30",
        ],
    )
    cfg_min["evaluation"]["benchmark"]["name"] = "MinimizeScoreBenchmark"
    dir_min = sub_min / "run"
    with create_run(normalize_recipe(cfg_min, base_dir=sub_min), run_dir=dir_min) as run:
        result = run.run()
        store = SnapshotStore(dir_min, FileRules(lambda _: True, "evoprompt-min"))
        prompt = store.load(result["selected_version"]).files[SEED_PROMPT].content.decode("utf-8")
        assert "QUALITY=4" in prompt


@pytest.mark.usefixtures("direct_evaluation")
def test_evoprompt_budget_exhaustion_stops_cleanly(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, evo_mode="de", popsize=4, budget=5)
    # Each worker call uses 30 tokens (20 input + 10 output); cap at 105 (mid-call boundary!)
    config["loop"]["budget"]["token_limit"] = 105
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        assert result["selected_version"] is not None
    report = read_report(directory)
    assert report["reason"] == "budget_exhausted"
    assert report["selected_evaluation"] is not None


@pytest.mark.usefixtures("direct_evaluation")
def test_evoprompt_mid_generation_interrupt_and_resume_reuses_metering(recipe_config, tmp_path, monkeypatch):
    config = recipe(recipe_config, tmp_path, evo_mode="de", popsize=4, budget=2, max_workers=1)
    directory = tmp_path / "run"
    slot_checkpoints = 0

    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        original = run._kernel.checkpoint

        def interrupt(label):
            nonlocal slot_checkpoints
            original(label)
            if label == "evoprompt:slot-recorded":
                slot_checkpoints += 1
                # Interrupt after init (1) + 2 slots of gen 0 (2, 3) -> mid-generation!
                if slot_checkpoints == 3:
                    raise InterruptedError("mid-generation-stop")

        monkeypatch.setattr(run._kernel, "checkpoint", interrupt)
        with pytest.raises(InterruptedError, match="mid-generation-stop"):
            run.run()

    worker_calls_before = len(_requests(tmp_path))
    target_calls_before = len(_target_calls(directory))
    # Init: 3 paraphrases + gen 0 slot 0 & slot 1 = 5 worker calls
    assert worker_calls_before == 5

    with resume_run(directory) as run:
        result = run.run()
        assert result["selected_version"] is not None

    report = read_report(directory)
    assert report["reason"] == "max_generations"
    # Total worker calls across full 2 generations = 3 init + 8 DE = 11 (ZERO repeated calls on resume!)
    assert len(_requests(tmp_path)) == 11
    # Train target calls = (1 root + 3 init + 8 DE) * 2 train tasks = 24 (ZERO repeated train evals!)
    train_calls = [row for row in _target_calls(directory) if row["split"] == "train"]
    assert len(train_calls) == 24
    assert len(_target_calls(directory)) > target_calls_before
    # Persisted usage ledger reflects exact 11 worker calls * 30 tokens = 330 known tokens (no double-counting)
    usage = report["usage"]
    assert usage["known_tokens"] == 11 * 30
    assert usage["known_calls"] == 11
