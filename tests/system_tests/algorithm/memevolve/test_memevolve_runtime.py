# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise MemEvolve tournaments (declarative + LiteAgent provider_code) and recovery."""

import json

import pytest
import yaml

from corsi.algorithm.memevolve.policy import AGENT_CONFIG_PATH, POLICY, RAIL_PATH, STORE_PATH
from corsi.cli import main
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.checkpoint.branch import create as create_branch
from corsi.kernel.checkpoint.contracts import IncompatibleCheckpoint
from corsi.kernel.recipe import RecipeError, load_recipe
from corsi.report.reporting import read_report
from tests.fixtures.memevolve_hotpotqa_smoke import prepare, prepare_provider_code

pytestmark = pytest.mark.replay_e2e


def test_memevolve_cli_selection_and_test_audit(tmp_path, capsys):
    recipe = prepare(tmp_path / "fixture")
    output = tmp_path / "run"
    assert main(["run", "--recipe", str(recipe), "--output", str(output), "--offline"]) == 0
    capsys.readouterr()
    code = main(["run", "--resume", "--output", str(output), "--offline", "--audit-final", "--format", "json"])
    stdout, stderr = capsys.readouterr()
    assert code == 0, stderr
    payload = json.loads(stdout)
    assert payload["selected_search"]["attempt_id"] == "attempt-0"
    audit = payload["final_audit"]
    assert audit["complete"] and audit["metrics"]["correct"] == 1
    assert [row["status"] for row in audit["items"]] == ["graded"]


def test_memevolve_resume_preserves_tournament_evidence(tmp_path):
    recipe = prepare(tmp_path / "fixture")
    output = tmp_path / "run"
    model_log = recipe.parent / "model.jsonl"

    def interrupt(label):
        if label == "checkpoint:before-commit":
            raise InterruptedError(label)

    with create_run(load_recipe(recipe), run_dir=output) as run:
        run._kernel.checkpoint = interrupt
        with pytest.raises(InterruptedError, match="checkpoint:before-commit"):
            run.run()
        before = read_report(output)
    requests = model_log.read_bytes().splitlines()
    # 2 candidates * (1 analyze + 2 optimize) = 6 worker calls
    assert len(requests) == 6
    assert not any(split in repr(requests) for split in ("val-0", "test-0"))
    optimize_requests = [
        json.loads(req)
        for req in requests
        if "Self-Evolving Memory System Analysis Agent" not in json.loads(req)[0]["content"]
    ]
    assert len(optimize_requests) == 4
    for request in optimize_requests:
        train = json.loads(request[1]["content"])["train"]
        assert all(row["input"] and row["outputs"][0]["answer"] == "wrong" for row in train)

    with resume_run(output) as run:
        result = run.run()
        selection_point = dict(source_run_id=run.run_id, checkpoint_id="round:1")
        selected = run._kernel.snapshots.load(result["selected_version"])
        assert json.loads(selected.files[POLICY].content) == dict(ranking="phrase", limit=1)
    after = read_report(output)
    assert result["reason"] == "stream_finished"
    decisions = [row["terminal"]["event"]["search_decision"]["status"] for row in result["attempts"]]
    assert decisions == ["promoted", "rejected"]
    assert len(after["evaluations"]) == 7
    assert after["evaluations"] == before["evaluations"]
    assert after["usage"]["known_tokens"] == before["usage"]["known_tokens"]
    assert model_log.read_bytes().splitlines() == requests
    with pytest.raises(IncompatibleCheckpoint, match="Choose a candidate point"):
        create_branch(output, tmp_path / "branch", selection=selection_point)


def test_memevolve_requires_budget_for_one_tournament(tmp_path):
    recipe = prepare(tmp_path / "fixture")
    config = yaml.safe_load(recipe.read_bytes())
    config["loop"]["max_attempts"] = 1
    recipe.write_text(yaml.safe_dump(config), encoding="utf-8")
    with pytest.raises(RecipeError, match="at least one full candidate tournament"):
        load_recipe(recipe)


def test_memevolve_provider_code_evolves_liteagent_rail_and_validates_on_val(tmp_path, capsys):
    recipe = prepare_provider_code(
        tmp_path / "fixture",
        behavior="standard",
        orchestrator_overrides={"validate_on_val": True, "selection_mode": "pareto"},
    )
    output = tmp_path / "run"
    assert main(["run", "--recipe", str(recipe), "--output", str(output), "--offline"]) == 0
    capsys.readouterr()
    code = main(["run", "--resume", "--output", str(output), "--offline", "--audit-final", "--format", "json"])
    stdout, stderr = capsys.readouterr()
    assert code == 0, stderr
    payload = json.loads(stdout)
    audit = payload["final_audit"]
    assert audit["complete"] and audit["metrics"]["correct"] == 1.0

    with resume_run(output) as run:
        selected = run._kernel.snapshots.load(payload["selected_version"])
        assert RAIL_PATH in selected.files
        assert STORE_PATH in selected.files
        assert "FAST_ROUTING" in selected.files[RAIL_PATH].content.decode("utf-8")
        assert yaml.safe_load(selected.files[AGENT_CONFIG_PATH].content)["rails"] == ["memory"]


def test_memevolve_provider_code_bounded_repair_and_accuracy_token_selection(tmp_path):
    recipe = prepare_provider_code(
        tmp_path / "fixture",
        behavior="repair",
        orchestrator_overrides={
            "selection_mode": "accuracy_token",
            "per_candidate_analysis": False,
            "max_fix_attempts": 2,
        },
    )
    output = tmp_path / "run"
    model_log = recipe.parent / "model.jsonl"
    with create_run(load_recipe(recipe), run_dir=output) as run:
        result = run.run()
        selected = run._kernel.snapshots.load(result["selected_version"])
        assert "FAST_ROUTING" in selected.files[RAIL_PATH].content.decode("utf-8")
    assert result["reason"] == "stream_finished"
    requests = [json.loads(line) for line in model_log.read_bytes().splitlines()]
    analyze_calls = [r for r in requests if "Self-Evolving Memory System Analysis Agent" in r[0]["content"]]
    repair_calls = [r for r in requests if "fixing static validation issues" in r[0]["content"]]
    # per_candidate_analysis=False shares 1 analysis across both slots; slot 0 triggers 1 repair call
    assert len(analyze_calls) == 1
    assert len(repair_calls) == 1


def test_memevolve_smoke_eval_eliminates_failing_candidate(tmp_path):
    recipe = prepare_provider_code(
        tmp_path / "fixture",
        behavior="smoke_fail",
        orchestrator_overrides={"smoke_eval_size": 1},
    )
    output = tmp_path / "run"
    with create_run(load_recipe(recipe), run_dir=output) as run:
        result = run.run()
    assert result["reason"] == "stream_finished"
    statuses = [row["terminal"]["event"]["status"] for row in result["attempts"]]
    # attempt-0 fails smoke accounting, attempt-1 succeeds and wins tournament
    assert statuses[0] == "failed"
    assert result["attempts"][1]["terminal"]["event"]["search_decision"]["status"] == "promoted"
