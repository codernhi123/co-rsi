# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated kernel candidate graph, journal operator identity, and prepared task splits contracts."""

import hashlib
import json
from types import SimpleNamespace

import pytest

from corsi.kernel.assembly import PreparationCall, RunConflict, _validate_prepared, create_run
from corsi.kernel.state.candidates import CandidateTree
from tests.support.recipe import journal, resolve
from tests.unit_tests.kernel.prepared_splits import SplitBenchmark, configure
from tests.unit_tests.kernel.runtime_scenarios import make_kernel


def test_attempt_tree_scopes_and_snapshot_aliases():
    events = [dict(kind="snapshot_recorded", record_id="root", snapshot=dict(snapshot_id="s0"))]
    for i, parent, child, status in [
        (0, "s0", "s1", "promoted"),
        (1, "s0", "sx", "rejected_gate"),
        (2, "s1", "s2", "promoted"),
        (3, "s1", None, "no_change"),
        (4, "s0", "sx", "failed"),
    ]:
        events.append(
            dict(
                kind="attempt_finished",
                record_id=f"a{i}:end",
                attempt_id=f"a{i}",
                parent=dict(snapshot_id=parent),
                candidate=dict(snapshot_id=child),
                status=status,
                reason="reason",
            )
        )
    tree = CandidateTree(SimpleNamespace(history=lambda: [dict(event=e) for e in events]))

    def ids(**kw):
        return [n["node_id"] for n in tree.query(**kw)]

    assert ids() == ["root", "a0", "a1", "a2", "a3", "a4"]
    assert ids(scope="ancestors", anchor="s2") == ["root", "a0"]
    assert ids(scope="parent_and_siblings", anchor="s1") == ["a0", "a1", "a4"]
    assert ids(scope="successful") == ["a0", "a2"]
    assert ids(status="no_change") == ["a3"]
    assert tree.nodes["a4"]["snapshot_id"] == tree.nodes["a1"]["snapshot_id"]
    assert tree.nodes["a3"]["parent_node_id"] == "a0"


@pytest.mark.parametrize("key", ["recipe:identity", "run"])
def test_journal_reuses_identical_identity_and_rejects_conflicts(tmp_path, key):
    current = dict(module="corsi.orchestration.operator.rollout.epoch_batch", name="EpochBatchSampler")
    if key == "recipe:identity":

        def identity(binding):
            return dict(
                config=dict(
                    target={},
                    scope={},
                    orchestrator=dict(operators={"rollout": binding}),
                )
            )
    else:

        def identity(binding):
            return dict(config=dict(implementation_id="recipe-v1", operators={"rollout": binding}))

    payload = json.dumps(identity(current))
    path = tmp_path / "runtime" / (hashlib.sha256(key.encode()).hexdigest() + ".json")
    path.parent.mkdir()
    path.write_text(payload)
    restored = journal(tmp_path, "identity-check")
    assert restored.get(key) == identity(current)
    assert restored.put(key, identity(current)) == identity(current)
    assert path.read_text() == payload
    with pytest.raises(ValueError, match="Runtime identity conflict"):
        restored.put(key, identity(dict(current, name="OtherSampler")))


def test_saved_scheduling_identity_resumes_and_rejects_changes(tmp_path):
    import copy

    sched_a = dict(quotas=dict(search=dict(frontier=2), compute=dict(slots=2)))
    old, root = make_kernel(tmp_path, max_attempts=0, scheduling=sched_a)
    old.run(root)
    before = copy.deepcopy(old.journal.get("run"))
    resumed, root = make_kernel(tmp_path, max_attempts=0, scheduling=sched_a)
    resumed.run(root)
    assert resumed.journal.get("run") == before


@pytest.mark.parametrize(
    ("max_attempts", "sched"),
    [
        (0, dict(quotas=dict(search=dict(frontier=3), compute=dict(slots=2)))),
        (1, dict(quotas=dict(search=dict(frontier=2), compute=dict(slots=2)))),
    ],
)
def test_saved_scheduling_identity_rejects_changes(tmp_path, max_attempts, sched):
    import copy

    sched_a = dict(quotas=dict(search=dict(frontier=2), compute=dict(slots=2)))
    old, root = make_kernel(tmp_path, max_attempts=0, scheduling=sched_a)
    old.run(root)
    before = copy.deepcopy(old.journal.get("run"))
    changed, root = make_kernel(tmp_path, max_attempts=max_attempts, scheduling=sched)
    with pytest.raises(ValueError, match="identity changed"):
        changed.run(root)
    assert changed.journal.get("run") == before
    assert not (tmp_path / "ops.log").exists()


@pytest.mark.parametrize(
    "attempts,splits",
    [
        (1, ["test"]),
        (0, []),
    ],
)
def test_prepared_splits_must_match_search_mode(recipe_config, tmp_path, attempts, splits):
    config = configure(recipe_config, attempts=attempts, splits=splits)
    benchmark = config["evaluation"]["benchmark"]
    benchmark["config"] = SplitBenchmark.resolve_config(benchmark["config"], base_dir=tmp_path)
    prepared = PreparationCall.prepare(
        benchmark, dict(directory=str(tmp_path), run_id="split-check", execution_id="prepare", deadline=None)
    )
    with pytest.raises(RunConflict, match="required task splits"):
        _validate_prepared(prepared, tmp_path, config)


@pytest.mark.usefixtures("local_component_checks")
def test_public_run_reports_missing_validation_split(recipe_config, tmp_path):
    recipe = resolve(configure(recipe_config, attempts=1, splits=["train", "test"]), tmp_path)
    directory = tmp_path / "run"
    with pytest.raises(RunConflict, match="required task splits"):
        with create_run(recipe, run_dir=directory):
            pytest.fail("Search accepted a benchmark without Validation tasks")
    assert not (tmp_path / "model.jsonl").exists()
