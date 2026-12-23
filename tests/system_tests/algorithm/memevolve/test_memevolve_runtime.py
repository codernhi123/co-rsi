# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise a complete local HotpotQA tournament and its recovery."""

import json

import pytest
import yaml

from corsi.cli import main
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.checkpoint.branch import create as create_branch
from corsi.kernel.checkpoint.contracts import IncompatibleCheckpoint
from corsi.kernel.recipe import RecipeError, load_recipe
from corsi.report.reporting import read_report
from tests.fixtures.memevolve_hotpotqa_smoke import POLICY, prepare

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
    assert len(requests) == 4
    assert not any(split in repr(requests) for split in ("val-0", "test-0"))
    for request in requests:
        train = json.loads(json.loads(request)[1]["content"])["train"]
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
    assert after["usage"]["known_tokens"] == before["usage"]["known_tokens"] == 120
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
