# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Checkpoint catalog, branch import and bound evaluation conditions."""

from collections import Counter

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.checkpoint import branch, catalog
from corsi.kernel.dispatch.worker import decode
from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder
from corsi.orchestration.runtime import OrchestrationRuntime
from tests.support.recipe import resolve
from tests.unit_tests.cli.commands import contents

pytestmark = pytest.mark.replay_e2e


def build_batch_source(recipe_config, tmp_path, *, rounds, candidates, workspace_edit=False):
    recipe_config["loop"]["max_attempts"] = rounds
    flow = recipe_config["orchestrator"]
    flow.update(use="multi_candidate", config={"candidate_count": candidates})
    if workspace_edit:
        flow["operators"]["optimize"] = dict(
            module="tests.support.workspace_edit",
            name="WorkspaceEdit",
        )
    source = tmp_path / "source"
    with create_run(resolve(recipe_config, tmp_path), run_dir=source) as run:
        assert run.run()["reason"] == "attempt_limit"
    return source


@pytest.mark.usefixtures("direct_evaluation")
def test_round_and_candidate_import_copy_only_selected_history(recipe_config, tmp_path):
    from corsi.report.reporting import read_report

    source = build_batch_source(recipe_config, tmp_path, rounds=2, candidates=2)
    result = read_report(source)
    assert result["status"] == "stopped"
    listed = catalog.history(source)
    run_id = listed["source_run_id"]
    assert result["run_id"] == run_id
    assert [row["completed_round"] for row in listed["checkpoints"]] == [1, 2]
    assert len(listed["candidates"]) == 5
    before = contents(source)
    point = dict(source_run_id=run_id, checkpoint_id="round:1")
    continued = tmp_path / "continued"
    preview = branch.preview(source, selection=point)
    restored = branch.create(source, continued, selection=point)
    assert {key: restored[key] for key in preview} == preview
    assert restored["start_round"] == 2
    node = next(row for row in listed["candidates"] if row["node_id"] == "attempt-0-candidate-1")
    later = next(row for row in listed["candidates"] if row["node_id"] == "attempt-1-candidate-0")
    assert later["snapshot_id"] not in restored["snapshots"]

    selection = {key: node[key] for key in ("source_run_id", "node_id", "snapshot_id")}
    with pytest.raises(ValueError, match="Selected node does not own the specified snapshot"):
        branch.preview(source, selection=dict(selection, snapshot_id=later["snapshot_id"]))
    origin, store, _ = catalog.open_source(source)
    selected = store.load(node["snapshot_id"])
    fresh = tmp_path / "fresh"
    candidate = branch.create(source, fresh, selection=selection)
    assert candidate["start_round"] == 1
    assert candidate["branched_from"]["snapshot_id"] == selected.snapshot_id
    assert len({origin.run_id, restored["run_id"], candidate["run_id"]}) == 3
    assert contents(source) == before
    offline = source.rename(tmp_path / "offline")
    with resume_run(continued) as run:
        assert run._kernel.journal.get("branch:state")["next_round"] == 2
        assert run._kernel.snapshots.load(selected.snapshot_id) == selected
    with resume_run(fresh) as run:
        root = run._kernel.snapshots.load(run.root_id)
        assert root.files == selected.files
        assert root.parent_id is None
        assert OrchestrationRuntime(run._kernel).import_round("multi_candidate") == (0, None)
    assert contents(offline) == before


def resume_inherited_validation(run, expected_pool):
    runtime = OrchestrationRuntime(run._kernel)
    runtime.evaluate("baseline", run.root_id, "val")
    start, state = runtime.import_round("multi_candidate", rescore="versions")
    assert start == 1
    assert set(state["versions"]) == expected_pool
    events = [row["event"] for row in run._kernel.archive.query(kind="evaluation_recorded")]
    reports = {
        event["evaluation_id"]: EvaluationRecorder(run._kernel.archive).load(event["evaluation_id"])[-1]["report"]
        for event in events
    }
    return events, reports


def evaluation_calls(reports):
    return Counter(
        (report["snapshot_id"], call["stage"])
        for report in reports.values()
        for item in report["items"]
        for call in item["calls"]
    )


@pytest.mark.usefixtures("local_component_checks")
def test_branch_candidate_count_override_and_inherited_validation(recipe_config, tmp_path):
    source = build_batch_source(
        recipe_config,
        tmp_path,
        rounds=1,
        candidates=2,
        workspace_edit=True,
    )
    _, _, identity = catalog.open_source(source)
    assert identity["config"]["orchestrator"]["config"]["candidate_count"] == 2
    history = catalog.history(source)
    point = dict(source_run_id=history["source_run_id"], checkpoint_id="round:1")
    pool = {identity["expected_root"], *(row["snapshot_id"] for row in history["candidates"])}
    assert len(pool) == 2
    output = tmp_path / "override"
    prepare_log = tmp_path / "new-prepare.log"
    overrides = dict(
        orchestrator=dict(config=dict(candidate_count=3)),
        loop=dict(max_attempts=2),
        evaluation=dict(
            benchmark=dict(
                module="tests.system_tests.cli.test_checkpoint",
                name="AlternateBenchmark",
                config=dict(log=str(prepare_log)),
            )
        ),
    )
    before = contents(source)
    preview = branch.preview(source, selection=point, overrides=overrides)
    created = branch.create(source, output, selection=point, overrides=overrides)
    assert {key: created[key] for key in preview} == preview
    assert contents(source) == before
    assert preview["rebuild"] == ["benchmark"]
    assert set(created["reevaluate"]) == pool
    assert {score["snapshot_id"] for score in created["previous_scores"]} == pool
    moved = source.rename(tmp_path / "offline")
    with resume_run(output) as run:
        assert run._kernel.orchestrator.config["candidate_count"] == 3
        run.run()
        kernel = run._kernel
        archive = kernel.archive
        starts = [row["event"]["attempt_id"] for row in archive.query(kind="attempt_started")]
        assert starts == [f"attempt-1-candidate-{slot}" for slot in range(3)]
        assert kernel.journal.get("multi-candidate-1:generated")["attempts"] == starts
        assert all(kernel.journal.get(f"{attempt}:optimize") is not None for attempt in starts)
        assert all(archive.get(f"{attempt}:terminal")["event"]["status"] == "no_change" for attempt in starts)
        assert not archive.query(kind="stage_result", stage="filter")
        assert not archive.query(kind="stage_result", stage="gate")
        observations = [row["event"] for row in archive.query(kind="evaluation_recorded")]
        assert all(event["conditions"]["grader_id"] == "recipe-test-alternate-grader" for event in observations)
        events = [event for event in observations if event["purpose"] == "val"]
        assert len(events) == 2
        reports = {
            event["evaluation_id"]: EvaluationRecorder(archive).load(event["evaluation_id"])[-1]["report"]
            for event in events
        }
        assert evaluation_calls(reports) == Counter(
            {(snapshot, stage): 1 for snapshot in pool for stage in ("execute", "grade")}
        )
        assert Counter(report["snapshot_id"] for report in reports.values()) == Counter(pool)
        assert all(report["split"] == "val" for report in reports.values())
        selected = decode(kernel.journal.get(f"call:{starts[0]}:select:identity")["input"])
        assert {version.snapshot_id: version.val_score for version in selected["versions"]} == {
            snapshot_id: 11 for snapshot_id in pool
        }
        assert [attempt.attempt_id for attempt in selected["history"]] == [
            "attempt-0-candidate-0",
            "attempt-0-candidate-1",
        ]
        assert all(not event["metadata"].get("imported_from") for event in events)
        assert run._kernel.journal.get("branch:import")["previous_scores"] == preview["previous_scores"]
    assert len(prepare_log.read_text().splitlines()) == 1
    assert contents(moved) == before


@pytest.mark.usefixtures("direct_evaluation")
def test_same_binding_reuse_regrade_and_reject_changes_on_reopen(recipe_config, tmp_path, monkeypatch):
    monkeypatch.delenv("CORSI_TEST_GRADER_REVISION", raising=False)
    components = "tests.system_tests.cli.test_checkpoint"
    recipe_config["evaluation"]["benchmark"].update(module=components, name="VersionedBenchmark")
    recipe_config["target"]["adapter"].update(module=components, name="VersionedTarget")
    flow = recipe_config["orchestrator"]
    flow.update(use="multi_candidate", config={"candidate_count": 2})
    flow["operators"]["optimize"] = dict(
        module="tests.support.workspace_edit",
        name="WorkspaceEdit",
    )
    source = tmp_path / "source"
    with create_run(resolve(recipe_config, tmp_path), run_dir=source) as run:
        run.run()
        rejected = run._kernel.archive.get("attempt-0-candidate-1:terminal")["event"]
        assert rejected["reason"] == "duplicate_instruction"
        assert not run._kernel.archive.query(kind="evaluation_recorded", attempt_id=rejected["attempt_id"])
    _, _, identity = catalog.open_source(source)
    assert identity["config"]["evaluation"]["benchmark"]["name"] == "VersionedBenchmark"
    assert identity["config"]["target"]["adapter"]["name"] == "VersionedTarget"
    listed = catalog.history(source)
    first = [node for node in listed["candidates"] if node["round"] == 1]
    assert [node["slot"] for node in first] == [0, 1]
    assert first[0]["snapshot_id"] == first[1]["snapshot_id"]
    assert first[0]["node_id"] != first[1]["node_id"]
    assert first[0]["status"] == "promoted" and first[0]["scores"]["val"] == {"score": 1}
    assert first[1]["status"] == "rejected_filter" and first[1]["scores"] == {}
    pool = {identity["expected_root"], first[0]["snapshot_id"]}
    assert len(pool) == 2
    point = dict(source_run_id=listed["source_run_id"], checkpoint_id="round:1")
    before = contents(source)
    for revision in (  # test-lint: allow-loop (branches one source run across sequential revisions sharing prepare.log)
        "compatible-upgrade",
        "changed-target",
        "changed-conditions",
    ):
        monkeypatch.setenv("CORSI_TEST_GRADER_REVISION", revision)
        output = tmp_path / revision
        created = branch.create(source, output, selection=point, overrides={"loop": {"max_attempts": 2}})
        changed = revision != "compatible-upgrade"
        rebuild = revision == "changed-conditions"
        assert created["rebuild"] == (["benchmark"] if rebuild else [])
        assert bool(created["previous_scores"]) == changed
        assert bool(created["inherit"]["evaluations"]) != changed
        if not changed:
            with monkeypatch.context() as upgrade:
                upgrade.setenv("CORSI_TEST_GRADER_REVISION", "changed-target")
                with pytest.raises(ValueError, match="Imported evaluation conditions changed"):
                    with resume_run(output):
                        pytest.fail("Changed conditions reached the runner")
            assert not list((output / "executions").iterdir())
        origin = source.rename(tmp_path / "offline") if rebuild else source
        with resume_run(output) as run:
            events, reports = resume_inherited_validation(run, pool)
            assert events
            if changed:
                assert set(created["reevaluate"]) == pool
                assert Counter(report["snapshot_id"] for report in reports.values()) == Counter(pool)
                assert all(event["conditions"]["grader_id"].endswith("-new-protocol") == rebuild for event in events)
                assert all(
                    report["conditions"].get("require_all_attempted", False) == (revision == "changed-target")
                    for report in reports.values()
                )
                assert all(not event["metadata"].get("imported_from") for event in events)
            else:
                assert created["reevaluate"] == []
                assert set(reports) == set(created["inherit"]["evaluations"])
                assert all(event["metadata"].get("imported_from") for event in events)
                assert not list((output / "executions").iterdir())
            runtime = OrchestrationRuntime(run._kernel)
            train = runtime.evaluate("next-rollout:train", run.root_id, "train", task_ids=("train",))
            assert train["complete"] and train["valid"] == 1
            assert train["conditions"]["grader"].endswith("-new-protocol") == rebuild
            assert train["conditions"].get("require_all_attempted", False) == (revision == "changed-target")
            assert not run._kernel.archive.evaluation("next-rollout:train")["event"]["metadata"].get("imported_from")
        assert len((tmp_path / "prepare.log").read_text().splitlines()) == (2 if rebuild else 1)
        assert contents(origin) == before
