# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Algorithm state encoding, import plans, and manifest version dispatch."""

import pytest

from corsi.contracts.models import AttemptStatus, AttemptSummary, Stage
from corsi.kernel.checkpoint.algorithm import decode_state, encode_state
from corsi.kernel.checkpoint.binding import checkpoint_for
from corsi.kernel.checkpoint.compatibility import accepts, normalize
from corsi.kernel.checkpoint.contracts import ImportContext, IncompatibleCheckpoint, UnsupportedStateVersion
from corsi.kernel.dispatch.worker import encode


def _history():
    return [
        AttemptSummary("attempt-0", "root", "child", AttemptStatus.PROMOTED, "promoted", Stage.GATE),
        AttemptSummary("attempt-1", "child", None, AttemptStatus.NO_CHANGE, "No actual diff"),
    ]


def test_history_fields_round_trip_without_python_type_names():
    state = dict(versions=["root", "child"], history=_history())
    payload = encode_state(state)
    assert payload["history"][0]["status"] == "promoted"
    assert "$type" not in payload["history"][0]
    restored = decode_state(payload)
    assert restored["history"] == state["history"]
    assert restored["versions"] == ["root", "child"]


def test_default_plan_lists_candidates_without_reusable_validation_scores():
    checkpoint = checkpoint_for("default")
    state = checkpoint.load(dict(versions=["a", "b", "c", "b"], history=[]), 1)
    context = ImportContext(
        source_config={},
        target_config={},
        scoring_context_changed=False,
        valid_validation_scores=frozenset({"a"}),
    )
    assert checkpoint.plan_import(state, context).reevaluate == ("b", "c")


def test_population_plan_keeps_candidate_order():
    checkpoint = checkpoint_for("population")
    state = checkpoint.load(dict(versions=["c", "a", "b"], history=[]), 1)
    context = ImportContext(
        source_config={},
        target_config={},
        scoring_context_changed=True,
        valid_validation_scores=frozenset({"a"}),
    )
    assert checkpoint.plan_import(state, context).reevaluate == ("c", "b")


def test_unknown_state_version_is_rejected():
    with pytest.raises(UnsupportedStateVersion, match="Unsupported algorithm state version: 2"):
        checkpoint_for("rrsi").load(dict(current="s7"), 2)


def test_rrsi_rejects_changed_scoring_conditions():
    context = ImportContext(source_config={}, target_config={}, scoring_context_changed=True)
    with pytest.raises(IncompatibleCheckpoint, match="scoring-dependent"):
        checkpoint_for("rrsi").plan_import(dict(current="s7"), context)


@pytest.mark.parametrize("method", ["skilladam", "memevolve"])
def test_same_run_candidate_decisions_cannot_be_inherited(method):
    checkpoint = checkpoint_for(method)
    state = dict(current="child", selection=["attempt-0", "evaluation"])
    assert checkpoint.load(encode_state(state), 1) == state
    with pytest.raises(IncompatibleCheckpoint, match="Choose a candidate point"):
        checkpoint.plan_import(state, ImportContext({}, {}, False))


def test_cross_read_is_limited_to_default_and_multi_candidate():
    assert accepts("default", "multi_candidate", 2)
    assert accepts("multi_candidate", "default", 1)
    assert not accepts("population", "default", 2)
    assert not accepts("default", "default", 3)


def test_unknown_manifest_schema_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="Unsupported checkpoint schema: 9"):
        normalize(tmp_path, dict(schema_version=9))


def test_schema_one_manifest_decodes_embedded_state(tmp_path):
    state = dict(versions=["root"], history=_history())
    manifest = dict(
        schema_version=1,
        method="default",
        completed_round=1,
        next_round=2,
        state=encode(state),
        requested_snapshots=["root"],
        snapshots=[],
        evaluations=["baseline"],
        metric_calls=3,
        planning_run_id="run-a",
    )
    view = normalize(tmp_path, manifest)
    assert view["legacy"] is True
    assert view["state"]["versions"] == ["root"]
    assert view["state"]["history"][0].attempt_id == "attempt-0"
    assert view["next_round"] == 2


def _context(*, scoring=False, source=None, target=None, scores=()):
    base = {"orchestrator": {"config": {"mode": "online"}}, "scope": {"files": ["prompt.md"]}}
    return ImportContext(
        source_config=source or base,
        target_config=target or base,
        scoring_context_changed=scoring,
        valid_validation_scores=frozenset(scores),
    )


def test_dump_protocol_accepts_publish_keywords():
    import inspect

    from corsi.kernel.checkpoint.contracts import AlgorithmCheckpoint

    parameters = inspect.signature(AlgorithmCheckpoint.dump).parameters
    assert parameters["index"].kind is inspect.Parameter.KEYWORD_ONLY
    assert parameters["baseline"].kind is inspect.Parameter.KEYWORD_ONLY
    assert parameters["index"].default == 0
    assert parameters["baseline"].default == "baseline"


@pytest.mark.parametrize(  # test-lint: allow-large-table (built-in algorithm registry sweep)
    "method,state,snapshots,evaluations",
    [
        ("default", dict(versions=["root", "child"], history=[]), ("root", "child"), ()),
        ("multi_candidate", dict(versions=["root", "child"], history=[]), ("root", "child"), ()),
        ("artifact_group", dict(current="lineup", role_history={}), ("lineup",), ()),
        (
            "tree_exploration",
            dict(versions=["root"], history=[], current="leaf"),
            ("root", "leaf"),
            (),
        ),
        ("population", dict(versions=["c", "a"], history=[]), ("c", "a"), ()),
        (
            "ace",
            dict(current="now", best="best", validated="seen"),
            ("now", "best", "seen"),
            ("attempt-3-reflection-0:train",),
        ),
        (
            "ahe",
            dict(current="now", best="best", comparison_versions=["old"], report="ahe-report"),
            ("now", "best", "old"),
            ("ahe-report",),
        ),
        (
            "opro",
            dict(versions=["root"], evaluations=["train-1", "train-2"]),
            ("root",),
            ("train-1", "train-2"),
        ),
        (
            "rrsi",
            dict(
                current="now",
                best_version="best",
                versions=["root"],
                history=[],
                report="rrsi-report",
                calibration={"evaluation_ids": ["cal-1"]},
            ),
            ("now", "best", "root"),
            ("rrsi-report", "cal-1"),
        ),
        (
            "skillopt",
            dict(current="now", best="best", previous_epoch="prev", validation="val-1", best_validation="val-0"),
            ("now", "best", "prev"),
            ("val-1", "val-0"),
        ),
        (
            "dgm",
            dict(archive=[dict(snapshot_id="node-a", eval_ids=["eval-a", "eval-b"])]),
            ("node-a",),
            ("eval-a", "eval-b"),
        ),
        (
            "hyperagents",
            dict(archive=[dict(snapshot_id="node-h", eval_ids=["eval-h"])]),
            ("node-h",),
            ("eval-h",),
        ),
        (
            "meta_harness",
            dict(versions=["root"], archive=[dict(snapshot_id="node-m", train_eval_id="train-m")]),
            ("root", "node-m"),
            ("train-m",),
        ),
        (
            "evo_harness",
            dict(current="now", best="best", validated="seen", best_validation="val-best"),
            ("now", "best", "seen"),
            ("val-best",),
        ),
        (
            "arbor",
            dict(
                tree=dict(
                    meta=dict(trunk_snapshot_id="trunk"),
                    nodes={"n1": dict(code_ref="code-1"), "n2": dict(code_ref=None)},
                ),
                eval_ids=["arbor:root:train", None, "baseline"],
            ),
            ("trunk", "code-1"),
            ("arbor:root:train", "baseline"),
        ),
    ],
)
def test_algorithm_dump_declares_snapshots_and_evaluations(method, state, snapshots, evaluations):
    saved = checkpoint_for(method).dump(state, index=3, baseline="base")
    assert saved.snapshots == snapshots
    assert saved.evaluations == evaluations
    assert "base" not in saved.evaluations
    assert saved.payload["versions"] == state["versions"] if "versions" in state else True


def test_undeclared_method_dump_omits_caller_baseline():
    from corsi.kernel.checkpoint.algorithm import JsonCheckpoint

    saved = JsonCheckpoint("custom").dump(dict(versions=["root"]), baseline="base")
    assert saved.evaluations == ()
    assert saved.snapshots == ("root",)


@pytest.mark.parametrize(
    "method,state",
    [
        ("tree_exploration", dict(versions=["root"], current="leaf")),
        ("ace", dict(current="now", best="best")),
        ("ahe", dict(current="now", best="best", report="ahe-report")),
        ("opro", dict(versions=["root"], evaluations=["train-1"])),
        ("rrsi", dict(current="now")),
        ("skillopt", dict(current="now", best="best")),
        ("dgm", dict(archive=[])),
        ("hyperagents", dict(archive=[])),
        ("meta_harness", dict(versions=["root"], archive=[])),
        ("evo_harness", dict(current="now", best="best")),
        ("arbor", dict(tree={}, eval_ids=[])),
    ],
)
def test_scoring_change_is_rejected_by_dependent_methods(method, state):
    with pytest.raises(IncompatibleCheckpoint, match="scoring-dependent|original method config"):
        checkpoint_for(method).plan_import(state, _context(scoring=True))


@pytest.mark.parametrize(  # test-lint: allow-large-table (built-in algorithm registry sweep)
    "method,state",
    [
        ("tree_exploration", dict(versions=["root"], current="leaf")),
        ("ahe", dict(current="now", best="best", report="ahe-report")),
        ("rrsi", dict(current="now")),
        ("dgm", dict(archive=[])),
        ("hyperagents", dict(archive=[])),
        ("meta_harness", dict(versions=["root"], archive=[])),
        ("evo_harness", dict(current="now", best="best")),
        ("arbor", dict(tree={}, eval_ids=[])),
        ("evoprompt", dict(population=["s1"], cur_best_id="s1", registry={"s1": {"eval_id": "e1"}})),
        ("adas", dict(archive=[{"snapshot_id": "s1", "train_eval_id": "e1"}])),
        ("modular_rsi", dict(retained_snapshots=["s1"], eval_ids=["e1"])),
        ("darwinx", dict(archive={"nodes": [{"snapshot_id": "s1"}]}, eval_ids=["e1"])),
        (
            "autosaddler",
            dict(
                seed_snapshot_id="s0",
                candidates={"C0": {"snapshot_id": "s0"}, "C1": {"snapshot_id": "s1"}},
                eval_ids=["baseline", "e1"],
            ),
        ),
        (
            "harness2",
            dict(
                root_snapshot_id="s0",
                best_snapshot_id="s1",
                last_adopted_snapshot_id="s1",
                libraries={"default": [{"task_id": "t1", "snapshot_id": "s1", "cue": "c", "lesson": "l", "evidence": "e"}]},
                eval_ids=["baseline", "t0:base1"],
            ),
        ),
        ("artifact_group", dict(current="lineup")),
        (
            "wallace",
            dict(
                tree=dict(
                    nodes={"seed": dict(snapshot_id="s1", evidence={"t1": dict(observed=dict(evaluation_ids=["e1"]))})}
                ),
                held_out_eval_ids={"seed": ["v1"]},
            ),
        ),
    ],
)
def test_unchanged_scoring_keeps_import_plan_empty(method, state):
    assert checkpoint_for(method).plan_import(state, _context()).reevaluate == ()


def test_opro_rejects_scope_change_before_import():
    source = {"orchestrator": {"config": {}}, "scope": {"files": ["a.md"]}}
    target = {"orchestrator": {"config": {}}, "scope": {"files": ["b.md"]}}
    with pytest.raises(IncompatibleCheckpoint, match="original Scope"):
        checkpoint_for("opro").plan_import(dict(versions=["root"]), _context(source=source, target=target))


def test_skillopt_rejects_method_config_change_before_import():
    source = {"orchestrator": {"config": {"epochs": 1}}, "scope": {}}
    target = {"orchestrator": {"config": {"epochs": 2}}, "scope": {}}
    with pytest.raises(IncompatibleCheckpoint, match="original method config"):
        checkpoint_for("skillopt").plan_import(dict(current="now"), _context(source=source, target=target))


def test_multi_candidate_plan_lists_candidates_without_reusable_validation_scores():
    state = checkpoint_for("multi_candidate").load(dict(versions=["a", "b", "a"], history=[]), 1)
    assert checkpoint_for("multi_candidate").plan_import(state, _context(scores={"a"})).reevaluate == ("b",)


def test_ace_mode_change_is_rejected_before_import():
    context = ImportContext(
        source_config={"orchestrator": {"config": {"mode": "online"}}},
        target_config={"orchestrator": {"config": {"mode": "offline"}}},
        scoring_context_changed=False,
    )
    with pytest.raises(IncompatibleCheckpoint, match="online and offline"):
        checkpoint_for("ace").plan_import(dict(current="s1"), context)


@pytest.mark.parametrize(
    ("method", "state", "expected_snapshots", "expected_evals"),
    [
        (
            "evoprompt",
            dict(
                population=["s0", "s1"],
                cur_best_id="s1",
                registry={"s0": {"eval_id": "e0"}, "s1": {"eval_id": "e1"}},
            ),
            ("s0", "s1"),
            ("e0", "e1"),
        ),
        (
            "adas",
            dict(archive=[{"snapshot_id": "s0", "train_eval_id": "e0"}, {"snapshot_id": "s1", "train_eval_id": "e1"}]),
            ("s0", "s1"),
            ("e0", "e1"),
        ),
        (
            "modular_rsi",
            dict(retained_snapshots=["s0", "s1"], eval_ids=["e0", "e1"]),
            ("s0", "s1"),
            ("e0", "e1"),
        ),
        (
            "darwinx",
            dict(archive={"nodes": [{"snapshot_id": "s0"}, {"snapshot_id": "s1"}]}, eval_ids=["e0", "e1"]),
            ("s0", "s1"),
            ("e0", "e1"),
        ),
        (
            "autosaddler",
            dict(
                seed_snapshot_id="s0",
                candidates={"C0": {"snapshot_id": "s0"}, "C1": {"snapshot_id": "s1"}},
                eval_ids=["baseline", "e1"],
            ),
            ("s0", "s1"),
            ("baseline", "e1"),
        ),
        (
            "harness2",
            dict(
                root_snapshot_id="s0",
                best_snapshot_id="s1",
                last_adopted_snapshot_id="s1",
                libraries={"default": [{"task_id": "t1", "snapshot_id": "s1", "cue": "c", "lesson": "l", "evidence": "e"}]},
                eval_ids=["baseline", "t0:base1"],
            ),
            ("s0", "s1"),
            ("baseline", "t0:base1"),
        ),
        (
            "wallace",
            dict(
                tree=dict(
                    nodes=[
                        dict(
                            node_id="seed",
                            snapshot_id="s0",
                            observed={"t1": dict(tally=dict(measured=1, passes=1, inconclusive=0), evaluation_ids=["e0"])},
                            inherited=[],
                        ),
                        dict(
                            node_id="attempt-00000001",
                            snapshot_id="s1",
                            observed={"t1": dict(tally=dict(measured=1, passes=0, inconclusive=0), evaluation_ids=["e1"])},
                            inherited=[],
                        ),
                    ]
                ),
                held_out_eval_ids={"seed": ["v0"]},
            ),
            ("s0", "s1"),
            ("e0", "e1", "v0"),
        ),
    ],
)
def test_new_algorithm_checkpoints_dump_load_and_guard_scoring_context(
    method, state, expected_snapshots, expected_evals
):
    checkpoint = checkpoint_for(method)
    saved = checkpoint.dump(state)
    assert saved.snapshots == expected_snapshots
    assert saved.evaluations == expected_evals
    assert checkpoint.load(saved.payload, checkpoint.state_version) == state
    with pytest.raises(IncompatibleCheckpoint, match="scoring-dependent"):
        checkpoint.plan_import(state, _context(scoring=True))


def test_ace_checkpoint_omits_train_evaluation_when_initial_rollout_failed():
    checkpoint = checkpoint_for("ace")
    failed = checkpoint.dump(dict(current="root", best="root", validated=None, rollout_recorded=False), index=0)
    assert failed.evaluations == ()
    succeeded = checkpoint.dump(dict(current="v1", best="root", validated=None, rollout_recorded=True), index=2)
    assert succeeded.evaluations == ("attempt-2-reflection-0:train",)


def test_wallace_checkpoint_collects_evaluations_from_real_search_tree():
    from corsi.algorithm.wallace.measurement import GapRules, Tally
    from corsi.algorithm.wallace.tree import Observation, PlacementRules, SearchTree

    tree = SearchTree(("t1", "t2"), gap=GapRules(task_episodes=4), placement=PlacementRules())
    tree.plant_seed(
        "s0",
        {
            "t1": Observation(Tally(measured=4, passes=3), evaluation_ids=("e-seed-1", "e-seed-2")),
            "t2": Observation(Tally(measured=4, passes=1), evaluation_ids=("e-seed-3",)),
        },
    )
    checkpoint = checkpoint_for("wallace")
    saved = checkpoint.dump(dict(tree=tree.to_state(), held_out_eval_ids={"seed": ["v-seed-1"]}))
    assert saved.snapshots == ("s0",)
    assert saved.evaluations == ("e-seed-1", "e-seed-2", "e-seed-3", "v-seed-1")
