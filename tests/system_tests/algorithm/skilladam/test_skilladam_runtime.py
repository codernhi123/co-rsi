# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise the bounded SkillAdam Recipe on local SearchQA batches."""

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

pytestmark = pytest.mark.replay_e2e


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
        "promoted", "rejected", "failed",
    ]
    report = read_report(output)
    assert len(report["evaluations"]) == 6
    assert report["evaluations"][:len(saved_evaluations)] == saved_evaluations
    requests = model_log.read_bytes().splitlines()
    assert requests[:2] == initial_requests
    assert len(requests) == 7
    assert report["usage"]["known_tokens"] == 210
    for request in requests[:2]:
        train = json.loads(json.loads(request)[1]["content"])["train"]
        assert all(row["input"] for row in train)
        assert [(row["task_id"], row["outputs"][0]["answer"]) for row in train] == [
            ("train-0", "42"), ("train-1", "incorrect"),
        ]
    proposal = json.loads(json.loads(requests[4])[1]["content"])
    assert len(proposal["memory"]["context"]["attempts"]) == 2
    assert proposal["budget"] == 1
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
