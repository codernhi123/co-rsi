# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""System tests for Dynamic Cheatsheet: cumulative stream, inline_block, Val selection, retries, and resume."""

from __future__ import annotations

import json

import pytest
import yaml

from corsi.algorithm.dynamic_cheatsheet.config import DC_END_MARKER, DC_START_MARKER
from corsi.cli import main
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import load_recipe
from corsi.report.reporting import read_report
from tests.fixtures.dynamic_cheatsheet_searchqa_smoke import prepare

pytestmark = [pytest.mark.replay_e2e]


def test_dynamic_cheatsheet_resume_and_frozen_audit(tmp_path, capsys):
    recipe = prepare(tmp_path / "fixture")
    output = tmp_path / "run"
    requests = recipe.parent / "model.jsonl"
    target = output / "dc-target.jsonl"

    def interrupt(label):
        if label == "checkpoint:before-commit":
            raise InterruptedError(label)

    with create_run(load_recipe(recipe), run_dir=output) as run:
        run._kernel.checkpoint = interrupt
        with pytest.raises(InterruptedError, match="checkpoint:before-commit"):
            run.run()
    first_request = requests.read_bytes().splitlines()
    assert len(first_request) == 1
    capsys.readouterr()
    assert main(["run", "--resume", "--output", str(output), "--offline", "--format", "json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["reason"] == "stream_finished"
    first = result["attempts"][0]["terminal"]["event"]
    assert result["selected_version"] == first["candidate"]["snapshot_id"]
    assert [row["terminal"]["event"]["status"] for row in result["attempts"]] == ["updated", "failed"]
    assert result["usage"]["known_tokens"] == 60
    calls = requests.read_bytes().splitlines()
    assert len(calls) == 2 and calls[:1] == first_request
    assert all(b"val-" not in row and b"test-" not in row for row in calls)
    for call in calls:
        msgs = json.loads(call)
        assert "CHEATSHEET REFERENCE CURATOR" in msgs[0]["content"]
        assert "## CURRENT INPUT" in msgs[1]["content"]
        assert "Final Answer:" in msgs[1]["content"]

    assert main(["run", "--resume", "--output", str(output), "--offline", "--audit-final", "--format", "json"]) == 0
    audit = json.loads(capsys.readouterr().out)["final_audit"]
    assert audit["complete"] and audit["metrics"]["correct"] == 1
    assert all(row["status"] == "graded" for row in audit["items"])
    rows = [json.loads(line) for line in target.read_bytes().splitlines()]
    assert [(row["task"], row["sheet"].strip()) for row in rows if row["split"] == "train"] == [
        ("train-0", "Answer briefly."),
        ("train-1", "Read the context."),
    ]
    assert {row["sheet"].strip() for row in rows if row["split"] == "test"} == {"Read the context."}
    assert requests.read_bytes().splitlines() == calls


def test_dynamic_cheatsheet_skips_empty_output(tmp_path):
    recipe = prepare(tmp_path / "fixture")
    config = yaml.safe_load(recipe.read_bytes())
    config["target"]["adapter"]["name"] = "EmptyOutputTarget"
    recipe.write_text(yaml.safe_dump(config), encoding="utf-8")
    output = tmp_path / "run"
    with create_run(load_recipe(recipe), run_dir=output) as run:
        result = run.run()
        assert result["selected_version"] == run.root_id
    assert [row["terminal"]["event"]["status"] for row in result["attempts"]] == ["failed", "failed"]
    requests = recipe.parent / "model.jsonl"
    assert not requests.exists() or not requests.read_bytes()
    rows = [json.loads(line) for line in (output / "dc-target.jsonl").read_bytes().splitlines()]
    assert [(row["task"], row["sheet"].strip()) for row in rows if row["split"] == "train"] == [
        ("train-0", "Answer briefly."),
        ("train-1", "Answer briefly."),
    ]


def test_dynamic_cheatsheet_inline_block_preserves_base_prompt_and_selects_best_val(tmp_path):
    base_prompt = "You are a strict base system prompt.\n"
    recipe = prepare(
        tmp_path / "fixture",
        target_path="prompts/system.md",
        initial_content=base_prompt,
        worker_name="InlineValSelectWorker",
        config_overrides={
            "storage_mode": "inline_block",
            "val_every_n_steps": 1,
            "select_best_val": True,
        },
    )
    output = tmp_path / "run"
    with create_run(load_recipe(recipe), run_dir=output) as run:
        result = run.run()
        selected = run._kernel.snapshots.load(result["selected_version"])
        final_text = selected.files["prompts/system.md"].content.decode("utf-8")
        # Base system prompt preserved intact, and step 0's superior validated cheatsheet selected over step 1's regression!
        assert final_text.startswith(base_prompt.strip())
        assert DC_START_MARKER in final_text and DC_END_MARKER in final_text
        assert "Read the context." in final_text
        assert "Corrupt guidance." not in final_text

    assert result["reason"] == "stream_finished"
    assert result["selected_evaluation"]["evaluation_id"] == "dc:val:step-1"
    # When val_every_n_steps divides max_attempts, final frozen validation is not duplicated.
    eval_ids = {ev["evaluation_id"] for ev in result.get("evaluations", [])}
    assert "dc:frozen-validation" not in eval_ids


def test_dynamic_cheatsheet_budget_exhausted_resume_keeps_committed_best(tmp_path):
    recipe = prepare(
        tmp_path / "fixture",
        config_overrides={"val_every_n_steps": 1, "select_best_val": True},
    )
    config = yaml.safe_load(recipe.read_bytes())
    config["loop"]["budget"] = {"token_limit": 55}
    recipe.write_text(yaml.safe_dump(config), encoding="utf-8")
    output = tmp_path / "run"

    # Interrupt right after step 1 pushes usage to 60 >= 55 (budget_exhausted) and before run finalizes,
    # so --resume genuinely re-enters DynamicCheatsheetOrchestrator.run() with stop_reason() == "budget_exhausted".
    commits = 0

    def interrupt_after_budget_exhausted(label):
        nonlocal commits
        if label == "checkpoint:before-commit":
            commits += 1
            if commits == 2:
                raise InterruptedError("simulated crash after budget exhaustion")

    with create_run(load_recipe(recipe), run_dir=output) as run:
        root_id = run.root_id
        run._kernel.checkpoint = interrupt_after_budget_exhausted
        with pytest.raises(InterruptedError, match="simulated crash after budget exhaustion"):
            run.run()

    with resume_run(output) as run:
        resumed = run.run()
    assert resumed["reason"] == "budget_exhausted"
    assert resumed["selected_version"] != root_id
    assert resumed["selected_evaluation"]["evaluation_id"] == "dc:val:step-1"
    report = read_report(output)
    val_evals = [ev for ev in report["evaluations"] if ev["evaluation_id"] == "dc:val:step-1"]
    assert len(val_evals) == 1
    assert val_evals[0]["metrics"]["correct"] == 1.0


def test_dynamic_cheatsheet_parse_retry_and_multi_round_refinement(tmp_path):
    recipe = prepare(
        tmp_path / "fixture",
        worker_name="RetryAndMultiRoundWorker",
        max_attempts=2,
        config_overrides={
            "max_parse_retries": 1,
            "max_num_rounds": 2,
        },
    )
    output = tmp_path / "run"
    with create_run(load_recipe(recipe), run_dir=output) as run:
        result = run.run()
        selected = run._kernel.snapshots.load(result["selected_version"])
        final_text = selected.files["prompts/cheatsheet.md"].content.decode("utf-8")
        assert "double-check" in final_text

    requests = [json.loads(line) for line in (recipe.parent / "model.jsonl").read_text(encoding="utf-8").splitlines()]
    # Call 0: forgot tags -> Call 1: FORMAT RETRY NOTICE succeeded -> Call 2: Round 2 saw PRIOR REFINEMENT ROUND ANSWERS!
    assert len(requests) == 3
    assert "FORMAT RETRY NOTICE" in requests[1][1]["content"]
    assert "PRIOR REFINEMENT ROUND ANSWERS" in requests[2][1]["content"]
