# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A branched OPRO round preserves scored texts and the earliest best selection."""

import json

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.checkpoint.branch import create as create_branch
from corsi.kernel.recipe import normalize_recipe
from corsi.report.reporting import read_report
from tests.system_tests.algorithm.opro.opro_recipe import GUIDE, PROMPT, opro_recipe

pytestmark = [pytest.mark.usefixtures("direct_evaluation"), pytest.mark.replay_e2e]


def test_opro_branch_uses_saved_train_history_and_delivers_earliest_best(recipe_config, tmp_path, monkeypatch):
    config = opro_recipe(recipe_config, tmp_path)
    config["orchestrator"]["config"]["candidate_count"] = 2
    config["worker"]["client"]["config"] = {"proposal_start": 1}
    source = tmp_path / "source"
    winner_evaluation = "attempt-0-candidate-1:candidate-train"

    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=source) as run:
        journal = run._kernel.journal
        original_event = journal.event

        def stop_at_first_checkpoint(record_id, kind, **fields):
            saved = original_event(record_id, kind, **fields)
            if record_id == "checkpoint:round:1" and kind == "checkpoint_committed":
                raise InterruptedError("first Train round committed")
            return saved

        monkeypatch.setattr(journal, "event", stop_at_first_checkpoint)
        with pytest.raises(InterruptedError, match="first Train round committed"):
            run.run()
        assert journal.get("run:finished") is None
        assert journal.get("call:attempt-1-candidate-0:diagnose:identity") is None
        selection = dict(source_run_id=run.run_id, checkpoint_id="round:1")
        root, weaker, winner = run.candidates()
        assert [node["status"] for node in (root, weaker, winner)] == [
            "root",
            "evaluated",
            "evaluated",
        ]

    source_report = read_report(source)
    source_evaluations = source_report["evaluations"]
    assert [row["evaluation_id"] for row in source_evaluations] == [
        "opro:initial-train",
        "attempt-0-candidate-0:candidate-train",
        winner_evaluation,
    ]
    assert [row["metrics"]["score"] for row in source_evaluations] == [0.5, 0, 1]
    assert source_report["evolution_tree"]["nodes"][0]["score"] == 0.5
    assert source_report["evolution_tree"]["nodes"][2]["score"] == 1
    source_messages = (tmp_path / "model.jsonl").read_bytes()
    initial_payloads = model_payloads(source_messages)
    assert len(initial_payloads) == 2 and initial_payloads[0] == initial_payloads[1]
    assert initial_payloads[0]["baseline_texts"] == {PROMPT: "Initial", GUIDE: "Guide"}
    assert [row["score"] for row in initial_payloads[0]["history"]] == [0.5]

    with pytest.raises(ValueError, match="original Scope"):
        create_branch(
            source,
            tmp_path / "changed-scope",
            selection=selection,
            overrides={"scope": {"editable": [PROMPT], "readonly": [GUIDE]}},
        )
    branch = tmp_path / "continued"
    branch_log = tmp_path / "branch-model.jsonl"
    create_branch(
        source,
        branch,
        selection=selection,
        overrides={"worker": {"client": {"config": {"log": str(branch_log), "proposal_start": 3}}}},
    )
    source.rename(tmp_path / "offline-source")
    with resume_run(branch) as run:
        assert [node["status"] for node in run.candidates()] == ["root", "evaluated", "evaluated"]
        result = run.run()
        assert result["selected_version"] == winner["snapshot_id"]
        assert result["selected_evaluation"]["evaluation_id"] == winner_evaluation
        equal, duplicate = run.candidates()[-2:]
        assert (equal["status"], duplicate["status"]) == ("evaluated", "rejected_filter")
        assert equal["snapshot_id"] != winner["snapshot_id"]
        assert {node["parent_node_id"] for node in run.candidates()[1:]} == {"root"}
        report = read_report(branch)
        assert report["selected_evaluation"]["evaluation_id"] == winner_evaluation
        assert run.evolution_tree() == report["evolution_tree"]
        evaluations = report["evaluations"]
        assert [row["split"] for row in evaluations] == ["train"] * 4
        assert all(row["complete"] and row["conditions"] == evaluations[0]["conditions"] for row in evaluations)
        assert evaluations[-1]["metrics"]["score"] == 1
        stored = run._kernel.snapshots.load(result["selected_version"])
        assert stored.files[PROMPT].content == b"Winner"
        assert stored.files[GUIDE].content == b"New guide"
        assert run.audit(result["selected_version"])["metrics"]["score"] == 1
    assert read_report(branch)["evaluations"][-1]["split"] == "test"
    continued_payloads = model_payloads(branch_log.read_bytes())
    assert len(continued_payloads) == 2 and continued_payloads[0] == continued_payloads[1]
    continued = continued_payloads[0]
    assert [row["score"] for row in continued["history"]] == [0, 0.5, 1]
    assert [row["evaluation_id"] for row in continued["history"]] == [
        source_evaluations[index]["evaluation_id"] for index in (1, 0, 2)
    ]
    assert continued["history"][0]["texts"] == {PROMPT: "Weaker", GUIDE: "Guide"}
    assert {row["task_id"] for row in continued["examples"]} == {"train"}
    assert (tmp_path / "model.jsonl").read_bytes() == source_messages


def model_payloads(log):
    return [json.loads(json.loads(line)[1]["content"]) for line in log.splitlines()]
