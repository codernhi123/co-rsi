# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise sequential snapshot consumption and replay of the SearchQA Recipe."""

import json

import pytest
import yaml

from corsi.cli import main
from corsi.kernel.assembly import create_run
from corsi.kernel.recipe import load_recipe
from tests.fixtures.dynamic_cheatsheet_searchqa_smoke import prepare

pytestmark = pytest.mark.replay_e2e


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
        inputs = json.loads(json.loads(json.loads(call)[1]["content"])["experience"])
        assert inputs["question"] and inputs["output"]["answer"] in ("unknown", "42")

    assert main(["run", "--resume", "--output", str(output), "--offline", "--audit-final", "--format", "json"]) == 0
    audit = json.loads(capsys.readouterr().out)["final_audit"]
    assert audit["complete"] and audit["metrics"]["correct"] == 1
    assert all(row["status"] == "graded" for row in audit["items"])
    rows = [json.loads(line) for line in target.read_bytes().splitlines()]
    assert [(row["task"], row["sheet"].strip()) for row in rows if row["split"] == "train"] == [
        ("train-0", "Answer briefly."), ("train-1", "Read the context."),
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
        ("train-0", "Answer briefly."), ("train-1", "Answer briefly."),
    ]
