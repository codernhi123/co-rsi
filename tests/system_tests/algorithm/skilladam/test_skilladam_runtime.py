# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""System tests for full SkillAdam: Stage 0, disjoint/same-batch gates, fallback diff, Momentum, and resume."""

from __future__ import annotations

import json

import pytest
import yaml

from corsi.cli import main
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.checkpoint.branch import create as create_branch
from corsi.kernel.checkpoint.contracts import IncompatibleCheckpoint
from corsi.kernel.recipe import load_recipe
from corsi.report.reporting import read_report
from corsi.substrate.metering.llm_meter import BudgetExhausted
from tests.fixtures.skilladam_searchqa_smoke import SKILL, prepare

pytestmark = [pytest.mark.replay_e2e]


def test_skilladam_searchqa_cli(tmp_path, capsys):
    recipe = prepare(tmp_path / "fixture")
    output = tmp_path / "run"
    assert main(["run", "--recipe", str(recipe), "--output", str(output), "--offline"]) == 0
    capsys.readouterr()
    code = main(["run", "--resume", "--output", str(output), "--offline", "--audit-final", "--format", "json"])
    result = capsys.readouterr()
    assert result.out, result.err
    payload = json.loads(result.out)
    assert code == 0, (result.err, payload.get("final_audit"))
    assert payload["final_audit"]["complete"]
    assert payload["final_audit"]["metrics"]["correct"] == 1, [
        (row["status"], row.get("reason")) for row in payload["final_audit"]["items"]
    ]
    assert payload["selected_search"]["attempt_id"] == "attempt-0"


def test_skilladam_searchqa_batches_and_resume(tmp_path):
    recipe = prepare(tmp_path / "fixture", rounds=3)
    readonly = "skills/other/SKILL.md"
    readonly_file = recipe.parent / "seed" / readonly
    readonly_file.parent.mkdir()
    readonly_file.write_bytes(b"Read-only reference.\n")
    config = yaml.safe_load(recipe.read_bytes())
    config["target"]["include"].append(readonly)
    config["scope"]["readonly"] = [readonly]
    recipe.write_text(yaml.safe_dump(config), encoding="utf-8")
    output = tmp_path / "run"
    model_log = recipe.parent / "model.jsonl"

    def interrupt(label):
        if label == "checkpoint:before-commit":
            raise InterruptedError(label)

    with create_run(load_recipe(recipe), run_dir=output) as run:
        run._kernel.checkpoint = interrupt
        with pytest.raises(InterruptedError, match="checkpoint:before-commit"):
            run.run()
        saved_evaluations = read_report(output)["evaluations"]
    initial_requests = model_log.read_bytes().splitlines()
    assert len(initial_requests) == 2

    with resume_run(output) as run:
        result = run.run()
        selection_point = dict(source_run_id=run.run_id, checkpoint_id="round:1")
        selection = result["selected_version"]
        assert run._kernel.snapshots.load(selection).files[SKILL].content == b"Read the context.\n"
        assert run._kernel.snapshots.load(selection).files[readonly].content == b"Read-only reference.\n"
    assert result["reason"] == "stream_finished"
    assert result["selected_search"]["attempt_id"] == "attempt-0"
    attempts = [record["terminal"]["event"] for record in result["attempts"]]
    assert [record.get("search_decision", {}).get("status", record["status"]) for record in attempts] == [
        "promoted",
        "rejected",
        "failed",
    ]
    report = read_report(output)
    assert len(report["evaluations"]) == 6
    assert report["evaluations"][: len(saved_evaluations)] == saved_evaluations
    requests = model_log.read_bytes().splitlines()
    assert requests[:2] == initial_requests
    assert len(requests) == 7
    assert report["usage"]["known_tokens"] == 210

    # Verify structured Markdown trajectories & Adam edit budget entered prompts
    iter0_user = json.loads(requests[0])[1]["content"]
    assert "## Trajectory 1: train-0" in iter0_user
    assert "## Trajectory 2: train-1" in iter0_user
    assert "at most **4 edits**" in iter0_user

    # Round 2 prompt reflects reduced variance-driven edit budget (1) and 2 tracked attempts in Optimization Memory
    iter2_user = json.loads(requests[4])[1]["content"]
    assert "at most **1 edits**" in iter2_user
    assert "iter_0: Read supplied context [addressed=yes, gate=accepted]" in iter2_user
    assert "iter_1: Read supplied context [addressed=yes, gate=rejected]" in iter2_user

    with pytest.raises(IncompatibleCheckpoint, match="Choose a candidate point"):
        create_branch(output, tmp_path / "branch", selection=selection_point)


def test_skilladam_budget_stop_keeps_committed_promotion(tmp_path):
    recipe = prepare(tmp_path / "fixture")

    def stop_after_decision(label):
        if label == "skilladam:decision":
            raise BudgetExhausted("budget_exhausted")

    with create_run(load_recipe(recipe), run_dir=tmp_path / "run") as run:
        run._kernel.checkpoint = stop_after_decision
        result = run.run()
        selected = run._kernel.snapshots.load(result["selected_version"])
        assert selected.files[SKILL].content == b"Read the context.\n"
    assert result["reason"] == "budget_exhausted"
    assert result["selected_search"]["attempt_id"] == "attempt-0"
    assert result["attempts"][0]["terminal"]["event"]["search_decision"]["status"] == "promoted"
    assert len((recipe.parent / "model.jsonl").read_bytes().splitlines()) == 1


def test_skilladam_stage0_repair_disjoint_gate_diagnostics_retry_and_empty_noop(tmp_path):
    recipe = prepare(
        tmp_path / "fixture",
        rounds=2,
        extra_train_tasks=6,
        worker_name="Stage0AndRetryWorker",
        config_overrides={
            "stage0_enabled": True,
            "stage0_size": 2,
            "stage0_attempts": 2,
            "validation_mode": "disjoint",
            "batch_size": 2,
            "validation_batch_size": 2,
            "sampling_strategy": "random",
            "patch_attempts": 2,
            "patch_fallback": True,
        },
    )
    output = tmp_path / "run"
    with create_run(load_recipe(recipe), run_dir=output) as run:
        result = run.run()
        selected = run._kernel.snapshots.load(result["selected_version"])
        skill_text = selected.files[SKILL].content.decode("utf-8")
        assert skill_text.startswith("---\nname: searchqa\n")
        assert "1. Read the context before answering." in skill_text

    assert result["reason"] == "stream_finished"
    attempts = [record["terminal"]["event"] for record in result["attempts"]]
    # attempt-stage0: promoted, attempt-0: promoted (after diagnostics retry!), attempt-1: no_change (empty patch)
    statuses = [record.get("search_decision", {}).get("status", record["status"]) for record in attempts]
    assert statuses == ["promoted", "promoted", "no_change"]

    requests = [json.loads(line) for line in (recipe.parent / "model.jsonl").read_text(encoding="utf-8").splitlines()]
    # Verify Stage 0 repair retry saw validation error & patch retry saw Detailed hunk diagnostics
    assert any("Previous Draft Validation Error" in req[1]["content"] for req in requests)
    assert any("Detailed hunk diagnostics:" in req[1]["content"] for req in requests)
