# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Compare the actual first calls after importing a completed round."""

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.checkpoint import branch, catalog
from corsi.kernel.dispatch.worker import decode
from corsi.kernel.recipe import normalize_recipe
from corsi.orchestration.runtime import OrchestrationRuntime
from tests.unit_tests.cli.commands import contents

pytestmark = pytest.mark.replay_e2e


def first_inputs(run):
    attempt = "attempt-1-candidate-0"
    journal = run._kernel.journal
    select = decode(journal.get(f"call:{attempt}:select:identity")["input"])
    rollout = decode(journal.get(f"call:{attempt}:rollout:identity")["input"])
    return (
        select["versions"],
        select["history"],
        select["ctx"].config["seed"],
        rollout["parent"],
        rollout["tasks"],
    )


@pytest.mark.usefixtures("direct_evaluation")
def test_batch_round_import_preserves_next_select_and_rollout(tmp_path, recipe_config, monkeypatch):
    source = tmp_path / "source"
    recipe_config["loop"]["max_attempts"] = 2
    flow = recipe_config["orchestrator"]
    flow.update(use="multi_candidate", config={"candidate_count": 1})
    recipe = normalize_recipe(recipe_config, base_dir=tmp_path)
    output = tmp_path / "continued"
    rollout_key = "attempt-1-candidate-0:rollout"
    actual_call = OrchestrationRuntime.call

    class FirstRolloutCompleted(Exception):
        pass

    def stop_after_rollout(runtime, operator, *, stage_input, key, adapt_inputs=None):
        value = actual_call(runtime, operator, stage_input=stage_input, key=key, adapt_inputs=adapt_inputs)
        if key == rollout_key:
            assert value["complete"]
            raise FirstRolloutCompleted
        return value

    monkeypatch.setattr(OrchestrationRuntime, "call", stop_after_rollout)
    with create_run(recipe, run_dir=source) as run:
        with pytest.raises(FirstRolloutCompleted):
            run.run()
        natural_inputs = first_inputs(run)
        versions, history, _, parent, tasks = natural_inputs
        assert len(versions) == 2 and len(history) == 1
        assert parent in {version.snapshot_id for version in versions}
        assert tasks
    listed = catalog.history(source)
    assert [row["completed_round"] for row in listed["checkpoints"]] == [1]
    before = contents(source)
    created = branch.create(
        source,
        output,
        selection=dict(source_run_id=listed["source_run_id"], checkpoint_id="round:1"),
    )
    assert created["start_round"] == 2
    offline = source.rename(tmp_path / "offline")
    (tmp_path / "seed/solver.py").unlink()
    worker_log = tmp_path / "model.jsonl"
    source_calls = worker_log.read_bytes()
    with resume_run(output) as run:
        assert run.run_id == created["run_id"]
        with pytest.raises(FirstRolloutCompleted):
            run.run()
        assert first_inputs(run) == natural_inputs
        started = run._kernel.archive.query(kind="attempt_started")
        assert [row["event"]["attempt_id"] for row in started] == ["attempt-1-candidate-0"]
    assert contents(offline) == before
    assert worker_log.read_bytes() == source_calls
