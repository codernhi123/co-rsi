# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Persistent checkpoint creation, restoration and branching through the Run API."""

import json
import os
import sys

import pytest

from tests.unit_tests.cli.commands import contents


@pytest.mark.replay_e2e
@pytest.mark.usefixtures("direct_evaluation")
def test_checkpoint_commit_window_and_destination_conflict(recipe_config, tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from corsi.kernel.assembly import create_run, resume_run
    from corsi.kernel.checkpoint import branch, catalog
    from corsi.kernel.recipe import normalize_recipe

    source = tmp_path / "source"
    destination = tmp_path / "destination"
    recipe_config["orchestrator"]["operators"]["optimize"] = {
        "module": "tests.support.workspace_edit",
        "name": "WorkspaceEdit",
    }
    recipe = normalize_recipe(recipe_config, base_dir=tmp_path)
    with create_run(recipe, run_dir=source) as run:

        def interrupt(label):
            if label == "checkpoint:before-commit":
                raise InterruptedError("checkpoint artifact saved")

        run._kernel.checkpoint = interrupt
        with pytest.raises(InterruptedError, match="checkpoint artifact saved"):
            run.run()
        assert not catalog.history(source)["checkpoints"]
        frozen = (source / "checkpoints/round-1.json").read_bytes()

    with resume_run(source) as run:
        result = run.run()
        assert len(run._kernel.archive.query(kind="checkpoint_committed")) == 1
        from corsi.kernel.checkpoint.publish import publish

        with pytest.raises(ValueError, match="Checkpoint content conflict"):
            publish(run._kernel, "default", 0, {"unexpected": True}, [run.root_id])
    assert (source / "checkpoints/round-1.json").read_bytes() == frozen
    selection = dict(source_run_id=result["run_id"], checkpoint_id="round:1")
    before = contents(source)
    with pytest.raises(InterruptedError, match="import cancelled"):
        branch.create(source, destination, selection=selection, cancelled=lambda: True)
    assert not destination.exists()

    def create():
        try:
            return branch.create(source, destination, selection=selection)["run_id"]
        except FileExistsError:
            return None

    with ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = list(workers.map(lambda _: create(), range(2)))
    assert sum(value is not None for value in outcomes) == 1
    assert contents(source) == before
    assert not list(tmp_path.glob(".checkpoint-*"))
    converted = tmp_path / "converted"
    branch.create(
        source,
        converted,
        selection=selection,
        overrides=dict(
            loop=dict(max_attempts=2),
            orchestrator=dict(
                use="multi_candidate",
            ),
        ),
    )
    with resume_run(converted) as run:
        run.run()
        started = run._kernel.archive.query(kind="attempt_started")
        assert [row["event"]["attempt_id"] for row in started] == ["attempt-1-candidate-0"]
    snapshot = next(path for path in (source / "snapshots").glob("*.json"))
    snapshot.write_bytes(snapshot.read_bytes() + b"corrupted")
    from corsi.substrate.storage.archive import EventValidationError

    with pytest.raises(EventValidationError):
        branch.create(source, tmp_path / "corrupt", selection=selection)
    assert not (tmp_path / "corrupt").exists()


@pytest.mark.live_env
@pytest.mark.usefixtures("local_component_checks")
@pytest.mark.skipif(
    os.environ.get("CORSI_TEST_LONG_CHECKPOINT") != "1",
    reason="opt-in managed storage measurement",
)
def test_storage_is_bound_to_selected_round(recipe_config, tmp_path):
    from corsi.kernel.assembly import create_run, resume_run
    from corsi.kernel.checkpoint import branch, catalog
    from corsi.kernel.recipe import normalize_recipe

    source = tmp_path / "long-run"
    recipe_config["loop"].update(max_attempts=5, total_timeout=None)
    recipe_config["orchestrator"]["operators"]["optimize"] = {
        "module": "tests.support.workspace_edit",
        "name": "WorkspaceEdit",
    }
    (tmp_path / "seed/solver.py").write_text("def solve():\n    return 3\n")
    with create_run(normalize_recipe(recipe_config, base_dir=tmp_path), run_dir=source) as run:

        def interrupt(label):
            if label == "checkpoint:before-commit" and run._kernel.archive.get("checkpoint:round:3"):
                raise InterruptedError("after three committed rounds")

        run._kernel.checkpoint = interrupt
        with pytest.raises(InterruptedError, match="three committed rounds"):
            run.run()
        run_id = run.run_id
    early = catalog.history(source)
    assert len(early["checkpoints"]) == 3
    assert early["candidates"][3]["status"] == "no_change"
    assert early["candidates"][3]["snapshot_id"] == early["candidates"][0]["snapshot_id"]
    select = dict(source_run_id=run_id, checkpoint_id="round:3")
    early_branch = branch.create(source, tmp_path / "branch-early", selection=select)

    with resume_run(source) as run:
        assert run.run()["run_id"] == run_id
    assert len(catalog.history(source)["checkpoints"]) == 5
    late = branch.create(source, tmp_path / "branch-late", selection=select)
    assert late["estimated_copy_bytes"] == early_branch["estimated_copy_bytes"]
    assert late["snapshots"] == early_branch["snapshots"]
    assert late["artifacts"] == early_branch["artifacts"]
    assert late["source_bytes"]["executions"] > early_branch["source_bytes"]["executions"]
    # Only the output directory spelling can affect initial metadata.
    assert abs(late["initial_bytes"] - early_branch["initial_bytes"]) < 32
    fields = ("source_bytes", "estimated_copy_bytes", "initial_bytes", "initial_bytes_by_category")
    for measurement in (early_branch, late):
        values = {key: measurement[key] for key in fields}
        sys.stdout.write(json.dumps(values, sort_keys=True) + "\n")  # noqa: TID251 -- JSON storage metrics
