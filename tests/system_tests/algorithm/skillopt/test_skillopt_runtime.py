"""Formal assembly, strict adoption, epoch memory and durable recovery."""

import json

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.checkpoint.branch import create as create_branch
from corsi.kernel.recipe import normalize_recipe
from corsi.report.reporting import read_report
from tests.system_tests.algorithm.skillopt.components import recipe

pytestmark = [pytest.mark.usefixtures("direct_evaluation"), pytest.mark.replay_e2e]


def requests(tmp_path):
    return [json.loads(line) for line in (tmp_path / "model.jsonl").read_text().splitlines()]


def test_skillopt_two_time_scales_strict_ties_and_memory(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path)
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        assert result["selected_version"] == run._kernel.journal.get("skillopt:step:2")["current"]
        state = run._kernel.journal.get("skillopt:step:2")
        assert state["meta_skill"] == "Preserve verified improvements."
        assert state["step_buffer"][0]["action"] == "reject"
    report = read_report(directory)
    scores = [(row["evaluation_id"], row["metrics"]["score"]) for row in report["evaluations"]]
    assert ("attempt-0-fast:candidate-val", 0.5) in scores
    assert ("attempt-1-fast:candidate-val", 0.5) in scores
    assert ("attempt-1-slow:candidate-val", 1) in scores
    fast = [
        json.loads(row[1]["content"])
        for row in requests(tmp_path)
        if "single minibatch" in row[0]["content"]
    ]
    assert fast[2]["meta_skill"] == "Preserve verified improvements."
    assert fast[2]["step_buffer"] == []  # a new epoch starts with a fresh step buffer
    assert '"task_id": "test"' not in json.dumps(requests(tmp_path))


@pytest.mark.parametrize("checkpoint", ["promotion:committed", "skillopt:update-committed"])
def test_skillopt_resume_reuses_completed_worker_and_evaluation(recipe_config, tmp_path, monkeypatch, checkpoint):
    config = recipe(recipe_config, tmp_path, max_steps=2)
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        original = run._kernel.checkpoint

        def interrupt(label):
            original(label)
            if label == checkpoint:
                raise InterruptedError(label)

        monkeypatch.setattr(run._kernel, "checkpoint", interrupt)
        with pytest.raises(InterruptedError):
            run.run()
    assert len(requests(tmp_path)) == 1
    with resume_run(directory) as run:
        run.run()
    # Two fast reflections, one meta call and one slow call. The first edit is never repeated.
    assert len(requests(tmp_path)) == 4
    calls = [json.loads(line) for line in (directory / "target-calls.jsonl").read_text().splitlines()]
    assert sum(row["split"] == "val" for row in calls) == 4


def test_partial_epoch_does_not_run_slow_update(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, max_steps=3)
    config["evaluation"]["benchmark"].update(
        module="tests.system_tests.algorithm.skillopt.components", name="TwoTrainBenchmark"
    )
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=tmp_path / "run") as run:
        run.run()
    assert len(requests(tmp_path)) == 3
    assert all("meta_skill_content" not in row[0]["content"] for row in requests(tmp_path))


def test_checkpoint_branch_keeps_epoch_memory_and_validation(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path)
    source, branch = tmp_path / "source", tmp_path / "branch"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=source) as run:
        run.run()
        selection = dict(source_run_id=run.run_id, checkpoint_id="round:2")
        source_state = run._kernel.journal.get("skillopt:step:1")
    branch_log = tmp_path / "branch-model.jsonl"
    with pytest.raises(ValueError, match="original method config"):
        create_branch(source, tmp_path / "changed-schedule", selection=selection,
            overrides={"orchestrator": {"config": {"batch_size": 2}}})
    create_branch(
        source, branch, selection=selection, overrides={"worker": {"client": {"config": {"log": str(branch_log)}}}}
    )
    source.rename(tmp_path / "offline-source")
    with resume_run(branch) as run:
        run.run()
        state = run._kernel.journal.get("skillopt:step:2")
        assert state["current"] == source_state["current"]
    first = json.loads(branch_log.read_text().splitlines()[0])
    payload = json.loads(first[1]["content"])
    assert payload["meta_skill"] == source_state["meta_skill"]
    assert payload["step_buffer"] == []


def test_epoch_step_buffer_contains_accepted_and_rejected_updates(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, num_epochs=1, max_steps=2)
    config["evaluation"]["benchmark"].update(
        module="tests.system_tests.algorithm.skillopt.components", name="TwoTrainBenchmark")
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=tmp_path / "run") as run:
        run.run()
        state = run._kernel.journal.get("skillopt:step:1")
    second = json.loads(requests(tmp_path)[1][1]["content"])
    assert second["step_buffer"][0]["action"] == "accept"
    assert [row["action"] for row in state["step_buffer"]] == ["accept", "reject"]
    assert state["step_buffer"][1]["score_before"] == state["step_buffer"][1]["score_after"] == 0.5
    assert state["step_buffer"][1]["rejected_edits"][0]["content"] == "Tie"


def test_unconditional_slow_update_keeps_best_and_branches_without_source(recipe_config, tmp_path):
    config = recipe(recipe_config, tmp_path, num_epochs=2, max_steps=2, slow_update_gate_with_selection=False)
    config["target"]["adapter"]["name"] = "RegressiveSlowTarget"
    source, branch = tmp_path / "source", tmp_path / "branch"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=source) as run:
        result = run.run()
        state = run._kernel.journal.get("skillopt:step:1")
        assert state["current"] != state["best"]
        assert state["validation"] is None
        assert result["selected_version"] == state["best"]
        selection = dict(source_run_id=run.run_id, checkpoint_id="round:2")
    report = read_report(source)
    ids = {row["evaluation_id"] for row in report["evaluations"]}
    assert "attempt-1-slow:candidate-val" not in ids
    assert "skillopt:final-val" in ids
    create_branch(source, branch, selection=selection,
                  overrides={"worker": {"client": {"config": {"log": str(tmp_path / "branch-model.jsonl")}}}})
    source.rename(tmp_path / "offline-source")
    with resume_run(branch) as run:
        assert run.run()["selected_version"] == state["best"]
