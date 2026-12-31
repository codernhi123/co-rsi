# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Generalized adversarial & boundary regression tests for Wallace RSI invariants (Waves A-D)."""

from __future__ import annotations

import copy
import math
from types import SimpleNamespace
from typing import Any

import pytest

from corsi.algorithm.wallace.checkpoint import WallaceCheckpoint
from corsi.algorithm.wallace.config import normalize_config
from corsi.algorithm.wallace.measurement import GapRules, Tally, measurement_step
from corsi.algorithm.wallace.operators.select.wallace_wrs_selector import WallaceWRSSelector
from corsi.algorithm.wallace.orchestrator import SEED, _Run
from corsi.algorithm.wallace.sampling import NodeStanding, SamplingRules, priorities
from corsi.algorithm.wallace.search_tree import REASONS
from corsi.algorithm.wallace.selection import rank_finalists
from corsi.algorithm.wallace.tree import Observation, PlacementRules, SearchTree
from corsi.contracts.models import OperatorContext, SelectInput, VersionSummary
from corsi.contracts.validation import InvalidEvaluationResult
from corsi.kernel.checkpoint.contracts import ImportContext, IncompatibleCheckpoint
from corsi.substrate.configuration import ConfigurationError

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Wave A — Algorithm, Math, Tree Search, Selection, Checkpoint & Orchestrator
# ---------------------------------------------------------------------------


def test_c1_1_managed_wrs_refuses_zero_weight_parents_and_records_real_priority() -> None:
    """Managed WRS must halt when all live nodes with failed tasks have weight 0.0,
    WallaceWRSSelector must reject zero-total-weight inputs, and live draws record real priority."""
    rules = SamplingRules(failed_limit=2.0, failed_power=1.0)
    tree = SearchTree(("t1",), gap=GapRules(task_episodes=1), sampling=rules, placement=PlacementRules())
    tree.plant_seed("snap-seed", {"t1": Observation(Tally(1, 0), ("e-s1",))})

    # Exhaust seed with 2 failed draws -> failed_penalty = 1.0 -> weight = 0.0.
    for i in (1, 2):  # test-lint: allow-loop
        d = tree.draw()
        assert d is not None
        out = tree.place(d.number, f"attempt-{i:08d}", f"snap-{i}", {"t1": Observation(Tally(0, 0), ())})
        assert out.node.dead

    standings, seed_rate, weights, drawable = tree.standings_and_weights()
    assert weights[SEED] == 0.0
    assert drawable == []

    # 1. Standalone WallaceWRSSelector must NOT silently turn zero weights into uniform [1.0].
    selector = WallaceWRSSelector()
    sel_input = SelectInput(
        step=3,
        versions=(VersionSummary("snap-seed"),),
        history=(),
        evolution_tree=dict(
            wallace_standings=[
                dict(
                    node_id=s.node_id,
                    pass_rate=s.pass_rate,
                    unique=s.unique,
                    climbed=s.climbed,
                    live_children=s.live_children,
                    in_progress=s.in_progress,
                    derived_depth=s.derived_depth,
                    failed_draws=s.failed_draws,
                )
                for s in standings
            ],
            wallace_seed_pass_rate=seed_rate,
            wallace_sampling=dict(failed_limit=2.0, failed_power=1.0),
            wallace_draw_seed="0:3",
            wallace_snapshot_nodes={"snap-seed": SEED},
        ),
    )
    with pytest.raises(ValueError, match="positive"):
        selector.run(sel_input, OperatorContext(call_id="sel-zero", config={}))

    # 2. Managed _refill() must NOT start an attempt when all candidates have weight 0.0.
    started: list[str] = []
    run = object.__new__(_Run)
    run.root = "snap-seed"
    run.tasks = ("t1",)
    run.val_tasks = ()
    run.metric = "correct"
    run.options = normalize_config({"proposal_concurrency": 1, "stall_draw_limit": 0})
    run.tree = tree
    run.runtime = SimpleNamespace(
        max_attempts=10,
        stop_reason=lambda: None,
        config={"run_seed": 0},
        operators=SimpleNamespace(select=selector),
        compute=lambda _k, op, *, request, **_kw: op.run(request, OperatorContext(call_id=_k, config={})),
        start=lambda aid, **_kw: started.append(aid),
        register_parent=lambda *_a, **_kw: None,
    )
    run.state = dict(
        phase="train",
        attempts={},
        placements={},
        batches={},
        work={},
        episodes=0,
        stalled=0,
        digested=[],
        digest_records={},
        digest_queue=[],
        digest_in_flight={},
        digest_retries={},
        digest_seq=0,
        imported_nodes=[],
    )
    assert run._refill() == []
    assert started == []

    # 3. Positive-weight managed draw records real WRS priority (not hardcoded 0.0).
    tree2 = SearchTree(("t1",), gap=GapRules(task_episodes=1), sampling=SamplingRules(), placement=PlacementRules())
    tree2.plant_seed("snap-seed", {"t1": Observation(Tally(1, 0), ("e-s1",))})
    expected_w = tree2.priorities()[SEED]
    assert expected_w > 0.0
    run.tree = tree2
    run.runtime.evaluation_report = lambda eid: {
        "evaluation_id": eid,
        "snapshot_id": "snap-seed",
        "split": "train",
        "items": [],
    }
    run.state["attempts"] = {}
    run._refill()
    assert len(tree2.open_draws) == 1
    assert tree2.open_draws[0].priority == pytest.approx(expected_w)


def test_c1_2_and_c1_3_triage_uses_measured_denominator_and_remaining_budget() -> None:
    """Triage must divide by tally.measured (never checkpoint) when rerun_limit stops early,
    and next_checkpoint must respect remaining rerun budget."""
    # C1-2a: parent 4/4 (1.0), candidate 1/1 measured + 2 inconclusive at checkpoint=2, rerun_limit=1.
    # spent=3 == 2+1 so missing=0; true rate is 1/1 == 1.0 -> must inherit=True!
    rules_r1 = GapRules(task_episodes=4, strictness=0.8, first_checkpoint=0.25, triage_tolerance=0.5, rerun_limit=1)
    step_keep = measurement_step(
        rules_r1,
        Tally(measured=1, passes=1, inconclusive=2),
        parent=Tally(4, 4),
        checkpoint=2,
    )
    assert step_keep.inherit is True
    assert step_keep.request == 0

    # C1-2b: parent 2/4 (0.5), candidate 1/1 measured + 2 inconclusive at checkpoint=2, rerun_limit=1.
    # True rate is 1/1 = 1.0 != 0.5 -> must NOT wrongly inherit; must escalate to checkpoint=4!
    step_escalate = measurement_step(
        rules_r1,
        Tally(measured=1, passes=1, inconclusive=2),
        parent=Tally(4, 2),
        checkpoint=2,
    )
    assert step_escalate.inherit is False
    assert step_escalate.checkpoint == 4
    assert step_escalate.request == 2

    # C1-3: rerun_limit=0, parent 4/4, candidate 0 measured + 1 inconclusive at checkpoint=1.
    # At checkpoint=2, 1 more episode can yield 1/1 == 1.0 -> must advance to checkpoint=2, not skip to 4!
    rules_r0 = GapRules(task_episodes=4, strictness=0.8, first_checkpoint=0.25, triage_tolerance=0.5, rerun_limit=0)
    step_c2 = measurement_step(
        rules_r0,
        Tally(measured=0, passes=0, inconclusive=1),
        parent=Tally(4, 4),
        checkpoint=1,
    )
    assert step_c2.checkpoint == 2
    assert step_c2.request == 1
    assert step_c2.inherit is False


@pytest.mark.parametrize(
    ("bad_score", "direction"),
    [
        (0.5, "maximize"),
        (0.75, "maximize"),
        (100, "maximize"),
        (1, "minimize"),
    ],
)
def test_c1_4_held_out_rejects_fractional_or_non_maximized_validation_scores(bad_score: Any, direction: str) -> None:
    """Validation must enforce maximized binary {0, 1} verdicts identically to Train _verdict()."""
    run = object.__new__(_Run)
    run.metric = "score"
    run.val_tasks = ("v1",)
    run.runtime = SimpleNamespace(stop_reason=lambda: None)
    run.tree = SearchTree(("t1",), gap=GapRules(task_episodes=1))
    run.state = dict(held_out={}, held_out_eval_ids={}, held_out_done_ordinals={}, held_out_failures=[])
    result = SimpleNamespace(
        key="held-out:seed:1",
        failed=False,
        value={
            "evaluation_id": "e-val-1",
            "complete": True,
            "conditions": {"metrics": {"score": {"direction": direction}}},
            "items": [{"task_id": "v1", "status": "graded", "scores": {"score": bad_score}}],
        },
    )
    with pytest.raises(InvalidEvaluationResult):
        run._held_out_done(result, SEED, ordinal=1)
    assert run.state["held_out_eval_ids"] == {}
    assert run.state["held_out_done_ordinals"] == {}


@pytest.mark.parametrize(
    ("tally", "expected"),
    [
        (Tally(measured=4, passes=4), False),
        (Tally(measured=4, passes=3), False),
        (Tally(measured=4, passes=2), True),
        (Tally(measured=2, passes=2, inconclusive=2), False),
        (Tally(measured=1, passes=1, inconclusive=3), False),
        (Tally(measured=2, passes=0, inconclusive=2), True),
        (Tally(measured=10, passes=3), True),
        (Tally(measured=0, passes=0, inconclusive=4), True),
    ],
)
def test_c1_5_can_gain_respects_measured_count(tally: Tally, expected: bool) -> None:
    rules = GapRules(task_episodes=4, strictness=0.8)
    assert rules.can_gain(tally) is expected


def test_c1_6_final_train_checkpoint_exports_train_phase_before_held_out_transition() -> None:
    """When the last Train settlement triggers held-out Val on the same step, the checkpoint
    published for that settlement must record phase='train' so branched runs can extend Train."""
    run = object.__new__(_Run)
    run.root = "snap-seed"
    run.tasks = ("t1",)
    run.val_tasks = ("v1",)
    run.metric = "correct"
    run.options = normalize_config({"gap": {"task_episodes": 1}, "held_out_episodes": 1})
    run.tree = SearchTree(("t1",), gap=GapRules(task_episodes=1))
    run.tree.plant_seed("snap-seed", {"t1": Observation(Tally(1, 0), ("e-s1",))})
    published: list[tuple[int, dict[str, Any]]] = []
    run.runtime = SimpleNamespace(
        max_attempts=0,
        stop_reason=lambda: None,
        config={"scheduling": {"search": {"frontier": 2}, "compute": {"slots": 2}}},
        commit_round=lambda method, idx, state, snaps=(): published.append((idx, copy.deepcopy(state))),
        record=lambda *_a, **_kw: None,
        load_record=lambda *_a, **_kw: None,
    )
    run.state = dict(
        phase="train",
        tree=run.tree.to_state(),
        work={"seed:episode:0:1": ("episode", SEED, "t1", 1)},
        attempts={},
        batches={SEED: dict(snapshot="snap-seed", tasks={"t1": dict(checkpoint=1, pending=1, episodes=[])})},
        placements={},
        committed_decisions=[],
        episodes=0,
        stalled=0,
        admitted_snapshots={"snap-seed": SEED},
        admitted_hashes={},
        imported_nodes=[],
        imported_evaluations=[],
        held_out={},
        held_out_eval_ids={},
        held_out_done_ordinals={},
        held_out_failures=[],
        held_out_retries={},
        held_out_recovery_round=0,
        digested=[],
        digest_records={},
        digest_queue=[],
        digest_in_flight={},
        digest_retries={},
        digest_seq=0,
        wrapper=dict(prefix=[], suffix=[]),
        stop_reason=None,
        checkpoint_index=0,
        pending_checkpoint_index=None,
    )
    run._checkpoint_dirty = False
    run._stop_reason = None

    # Simulate one step settling SEED with max_attempts=0 -> triggers _start_held_out() AND _checkpoint_dirty.
    step_done = {"n": 0}

    def _wait():
        step_done["n"] += 1
        return (
            SimpleNamespace(
                key="seed:episode:0:1",
                failed=False,
                value={
                    "evaluation_id": "m:seed:episode:0:1",
                    "complete": True,
                    "conditions": {"metrics": {"correct": {"direction": "maximize"}}},
                    "items": [{"task_id": "t1", "status": "graded", "scores": {"correct": 0}}],
                },
            ),
        )

    stream = SimpleNamespace(
        index=0,
        pending=("seed:episode:0:1",),
        queued=(),
        managed_key=lambda k: f"m:{k}",
        wait_completed=_wait,
        commit=lambda **kw: setattr(stream, "pending", ()),
    )
    run.search = stream
    run.tree = SearchTree(("t1",), gap=GapRules(task_episodes=1))
    run._run_main_stream()

    assert len(published) == 1
    assert published[0][1]["phase"] == "train"
    assert published[0][1]["held_out"] == {}
    assert run.state["phase"] == "held_out"


def test_c1_7_rebuild_imported_work_clears_dropped_attempt_hashes_and_snapshots() -> None:
    """Dropping an unplaced in-flight attempt during branch import must also remove its
    admitted_snapshots and admitted_hashes entries so it is not permanently blacklisted."""
    tree = SearchTree(("t1",), gap=GapRules(task_episodes=1))
    tree.plant_seed("snap-seed", {"t1": Observation(Tally(1, 0), ("e-s1",))})
    d = tree.draw()
    assert d is not None

    run = object.__new__(_Run)
    run.root = "snap-seed"
    run.tasks = ("t1",)
    run.val_tasks = ()
    run.metric = "correct"
    run.options = normalize_config({"gap": {"task_episodes": 1}})
    run.tree = tree
    run.runtime = SimpleNamespace(max_attempts=0, stop_reason=lambda: None, config={"run_seed": 0})
    run.state = dict(
        phase="train",
        tree=tree.to_state(),
        work={},
        attempts={"attempt-00000001": dict(draw=d.number, base=SEED, focus=["t1"], snapshot="snap-b")},
        batches={"attempt-00000001": dict(snapshot="snap-b", tasks={})},
        placements={},
        committed_decisions=[],
        admitted_snapshots={"snap-seed": SEED, "snap-b": "attempt-00000001"},
        admitted_hashes={"hash-seed": SEED, "hash-b": "attempt-00000001"},
        imported_nodes=[],
        imported_evaluations=[],
        digested=[],
        digest_records={},
        digest_queue=[],
        digest_in_flight={},
        digest_retries={},
        digest_seq=0,
    )
    run._rebuild_imported_work()
    assert "snap-b" not in run.state["admitted_snapshots"]
    assert "hash-b" not in run.state["admitted_hashes"]
    assert run.state["admitted_snapshots"] == {"snap-seed": SEED}
    assert run.state["admitted_hashes"] == {"hash-seed": SEED}


def test_c1_8_verdict_handles_incomplete_report_with_empty_items() -> None:
    run = object.__new__(_Run)
    run.metric = "correct"
    run.search = SimpleNamespace(managed_key=lambda k: f"m:{k}")
    result = SimpleNamespace(
        key="seed:episode:0:1",
        value={
            "evaluation_id": "m:seed:episode:0:1",
            "complete": False,
            "conditions": {"metrics": {"correct": {"direction": "maximize"}}},
            "items": [],
        },
    )
    assert run._verdict(result, "t1") == (None, None)


def test_c1_9_branch_import_applies_child_seed_sampling_placement_and_rejects_gap_change() -> None:
    tree = SearchTree(("t1",), gap=GapRules(task_episodes=2), sampling=SamplingRules(random_seed=42, promise=0.0))
    tree.plant_seed("snap-seed", {"t1": Observation(Tally(2, 0), ("e-s1", "e-s2"))})
    saved_state = {"tree": tree.to_state()}

    # 1. plan_import rejects incompatible gap override on child branch.
    cp = WallaceCheckpoint()
    bad_ctx = ImportContext(
        source_config={"orchestrator": {"config": {"gap": {"task_episodes": 2}}}},
        target_config={"orchestrator": {"config": {"gap": {"task_episodes": 4}}}},
        scoring_context_changed=False,
    )
    with pytest.raises(IncompatibleCheckpoint):
        cp.plan_import(saved_state, bad_ctx)

    # 2. _rebuild_imported_work applies child run_seed, sampling, and placement onto restored tree.
    run = object.__new__(_Run)
    run.root = "snap-seed"
    run.tasks = ("t1",)
    run.val_tasks = ()
    run.metric = "correct"
    run.options = normalize_config(
        {
            "gap": {"task_episodes": 2},
            "sampling": {"promise": 1.5},
            "placement": {"require_gain": True, "blank_root_net_passes": 3},
        }
    )
    run.runtime = SimpleNamespace(max_attempts=0, stop_reason=lambda: None, config={"run_seed": 99})
    run.tree = SearchTree.from_state(saved_state["tree"])
    run.state = dict(
        phase="train",
        tree=saved_state["tree"],
        work={},
        attempts={},
        batches={},
        placements={},
        committed_decisions=[],
        admitted_snapshots={"snap-seed": SEED},
        admitted_hashes={},
        imported_nodes=[],
        imported_evaluations=[],
        digested=[],
        digest_records={},
        digest_queue=[],
        digest_in_flight={},
        digest_retries={},
        digest_seq=0,
    )
    run._rebuild_imported_work()
    assert run.tree.sampling.random_seed == 99
    assert run.tree.sampling.promise == 1.5
    assert run.tree.placement.require_gain is True
    assert run.tree.placement.blank_root_net_passes == 3


def test_c1_10_rank_finalists_training_weight_zero_falls_back_to_train_when_no_held_out() -> None:
    tree = SearchTree(("t1", "t2"), gap=GapRules(task_episodes=1))
    seed = tree.plant_seed(
        "snap-seed",
        {"t1": Observation(Tally(1, 0), ("e1",)), "t2": Observation(Tally(1, 0), ("e2",))},
    )
    d = tree.draw()
    assert d is not None
    cand = tree.place(
        d.number,
        "attempt-00000001",
        "snap-win",
        {"t1": Observation(Tally(1, 1), ("e3",)), "t2": Observation(Tally(1, 1), ("e4",))},
    ).node
    ranked = rank_finalists(seed, [cand], {}, training_weight=0.0)
    assert ranked[0].node_id == "attempt-00000001"


@pytest.mark.parametrize(
    "bad_cfg",
    [
        {"gap": {"task_episodes": 2.5}},
        {"gap": {"rerun_limit": 1.5}},
        {"gap": {"task_episodes": True}},
        {"sampling": {"max_focus_tasks": 2.5}},
        {"sampling": {"max_focus_tasks": True}},
        {"placement": {"blank_root_net_passes": "2"}},
        {"placement": {"blank_root_net_passes": math.nan}},
        {"placement": {"blank_root_loss_budget": math.nan}},
        {"placement": {"require_gain": "false"}},
    ],
)
def test_c1_11_config_rejects_invalid_policy_types_and_nan(bad_cfg: dict[str, Any]) -> None:
    with pytest.raises(ConfigurationError):
        normalize_config(bad_cfg)


def test_c1_12_binary_score_consistency_between_eval_and_digester() -> None:
    run = object.__new__(_Run)
    run.metric = "correct"
    assert run._item_passed({"status": "graded", "scores": {"correct": True}}) is True
    assert run._item_passed({"status": "graded", "scores": {"correct": False}}) is False
    assert run._item_passed({"status": "graded", "scores": {"correct": 1}}) is True
    assert run._item_passed({"status": "graded", "scores": {"correct": 0}}) is False
    assert run._item_passed({"status": "graded", "scores": {"correct": 0.5}}) is None
    assert run._item_passed({"status": "graded", "scores": {"correct": 1.5}}) is None


def test_c1_13_priorities_guards_degenerate_seed_rate_and_depth() -> None:
    s = NodeStanding(
        node_id=SEED,
        pass_rate=0.0,
        unique=0.0,
        climbed=False,
        live_children=0,
        in_progress=0,
        derived_depth=0,
        failed_draws=0,
    )
    with pytest.raises(ValueError):
        priorities([s], seed_pass_rate=0.0, rules=SamplingRules())
    out = priorities([s], seed_pass_rate=0.25, rules=SamplingRules(depth_power=0.5))
    assert math.isfinite(out[SEED])


def test_c1_14_operator_done_rejects_dict_noop_snapshot() -> None:
    tree = SearchTree(("t1",), gap=GapRules(task_episodes=1))
    tree.plant_seed("snap-seed", {"t1": Observation(Tally(1, 0), ("e-s1",))})
    d = tree.draw()
    assert d is not None
    finished: list[tuple[str, str, str]] = []
    run = object.__new__(_Run)
    run.tree = tree
    run.runtime = SimpleNamespace(finish_attempt=lambda aid, st, rsn, **_kw: finished.append((aid, st, rsn)))
    run.state = dict(
        attempts={"attempt-00000001": dict(draw=d.number, base=SEED, focus=["t1"], ref="e-s1", snapshot=None)},
        placements={},
        stalled=0,
    )
    res_same = SimpleNamespace(key="attempt-00000001:optimize", failed=False, value={"snapshot_id": "snap-seed"})
    assert run._operator_done(res_same, "attempt-00000001", "optimize") == []
    assert finished == [("attempt-00000001", "failed", "no_candidate_change")]


def test_c1_15_fallback_refill_skips_zero_evidence_node_instead_of_aborting() -> None:
    """When select_op is None, a live node lacking observed evidence must not abort _refill()
    and starve SEED."""
    tree = SearchTree(("t1", "t2"), gap=GapRules(task_episodes=1))
    tree.plant_seed(
        "snap-seed",
        {"t1": Observation(Tally(1, 0), ("e-s1",)), "t2": Observation(Tally(1, 0), ("e-s2",))},
    )
    d1 = tree.draw()
    assert d1 is not None
    # Create a live node with observed evidence empty on both tasks (all inherited or unreceipted).
    tree.place(
        d1.number,
        "attempt-00000001",
        "snap-1",
        {"t1": Observation(Tally(1, 1), ()), "t2": Observation(Tally(1, 0), ())},
    )
    started: list[str] = []
    run = object.__new__(_Run)
    run.root = "snap-seed"
    run.tasks = ("t1", "t2")
    run.val_tasks = ()
    run.metric = "correct"
    run.options = normalize_config({"proposal_concurrency": 1, "stall_draw_limit": 0})
    run.tree = tree
    run.runtime = SimpleNamespace(
        max_attempts=5,
        stop_reason=lambda: None,
        config={"run_seed": 0},
        operators=None,
        start=lambda aid, **_kw: started.append(aid),
        evaluation_report=lambda eid: {"evaluation_id": eid, "snapshot_id": "snap-seed", "split": "train", "items": []},
    )
    run.state = dict(
        phase="train",
        attempts={},
        placements={},
        batches={},
        work={},
        episodes=0,
        stalled=0,
        digested=[],
        digest_records={},
        digest_queue=[],
        digest_in_flight={},
        digest_retries={},
        digest_seq=0,
        imported_nodes=[],
    )
    run._refill()
    assert len(started) == 1
    assert run.state["attempts"][started[0]]["base"] == SEED


def test_c1_16_to_18_tree_place_ordinals_live_leaves_reasons_and_filter_stage() -> None:
    # C1-16: extraneous non-train task key with measured > 0 must NOT bypass unmeasured check in place().
    tree = SearchTree(("t1",), gap=GapRules(task_episodes=1), placement=PlacementRules(require_gain=False))
    tree.plant_seed("snap-seed", {"t1": Observation(Tally(1, 0), ("e-s1",))})
    d = tree.draw()
    assert d is not None
    outcome = tree.place(
        d.number,
        "attempt-00000001",
        "snap-1",
        {"t1": Observation(Tally(0, 0), ()), "non_train_extra": Observation(Tally(1, 1), ("e-x",))},
    )
    assert outcome.node.dead is True
    assert outcome.reason == "blank_root_gate_no_measured_episodes"

    # C1-17: _queue_task next ordinal uses max existing ordinal + 1, not len(episodes) + 1.
    run = object.__new__(_Run)
    run.tasks = ("t1",)
    run.tree = SearchTree(("t1",), gap=GapRules(task_episodes=3))
    run.state = dict(
        batches={
            SEED: dict(
                snapshot="snap-seed",
                tasks={"t1": dict(checkpoint=3, pending=0, episodes=[(1, "e1", True), (3, "e3", False)])},
            )
        },
        work={},
    )
    reqs = run._queue_task(SEED, "t1", 0)
    assert [r["key"] for r in reqs] == ["seed:episode:0:4"]

    # C1-18a: from_state on empty tree sets placed_counter >= 0 (never -1).
    empty = SearchTree(("t1",))
    st = empty.to_state()
    st.pop("placed_counter")
    restored_empty = SearchTree.from_state(st)
    assert restored_empty._placed_counter == 0

    # C1-18b: live_leaves ignores dead children placed under a live node.
    st2 = tree.to_state()
    # Mark attempt-00000001 as dead under SEED in restored state.
    for row in st2["nodes"]:
        if row["node_id"] == "attempt-00000001":
            row["placed_under"] = SEED
            row["dead"] = True
    restored2 = SearchTree.from_state(st2)
    assert [n.node_id for n in restored2.live_leaves()] == [SEED]

    # C1-18c: REASONS contains blank_root_gate_no_measured_episodes.
    assert "blank_root_gate_no_measured_episodes" in REASONS

    # C1-18d: _finish marks filtering attempt with stage="filter", not "evaluate".
    fin_calls: list[dict[str, Any]] = []
    run_fin = object.__new__(_Run)
    run_fin.root = "snap-seed"
    run_fin.tasks = ("t1",)
    run_fin.val_tasks = ()
    run_fin.metric = "correct"
    run_fin.options = normalize_config({"gap": {"task_episodes": 1}})
    run_fin.tree = SearchTree(("t1",), gap=GapRules(task_episodes=1))
    run_fin.tree.plant_seed("snap-seed", {"t1": Observation(Tally(1, 0), ("e-s1",))})
    run_fin._stop_reason = "cancelled"
    run_fin.runtime = SimpleNamespace(
        stop_reason=lambda: "cancelled",
        terminal=lambda _aid: None,
        finish_attempt=lambda aid, st, rsn, **kw: fin_calls.append({"aid": aid, "stage": kw.get("stage")}),
        record=lambda *_a, **_kw: None,
        load_record=lambda *_a, **_kw: None,
        finish_selected=lambda reason, versions, selected, **_kw: {"reason": reason, "selected": selected},
    )
    run_fin.state = dict(
        phase="train",
        tree=run_fin.tree.to_state(),
        attempts={"attempt-00000001": {"draw": None, "snapshot": "snap-1", "filtering": True}},
        placements={},
        committed_decisions=[],
        imported_nodes=[],
        held_out={},
        held_out_eval_ids={},
        held_out_failures=[],
        stop_reason="cancelled",
    )
    run_fin._finish()
    assert fin_calls == [{"aid": "attempt-00000001", "stage": "filter"}]


# ---------------------------------------------------------------------------
# Wave B — Digester, Trace Adapter & SQLite DB
# ---------------------------------------------------------------------------


def test_c2_1_acp_trace_pairs_tool_calls_and_coalesces_streaming_chunks() -> None:
    from corsi.algorithm.wallace.digester.trace_adapter import clean_corsi_episode

    item = {
        "status": "graded",
        "scores": {"correct": 0},
        "public_feedback": {"input": "Find foo in bar.py"},
        "calls": [
            {
                "stage": "execute",
                "result": {
                    "output": {
                        "answer": "Not found",
                        "events": [
                            {"kind": "thought", "payload": {"sessionUpdate": "agent_thought_chunk", "content": "Let "}},
                            {
                                "kind": "thought",
                                "payload": {"sessionUpdate": "agent_thought_chunk", "content": "me grep."},
                            },
                            {
                                "kind": "tool_call",
                                "payload": {
                                    "sessionUpdate": "tool_call",
                                    "toolCallId": "tc-1",
                                    "title": "shell",
                                    "rawInput": {"command": "grep foo bar.py"},
                                },
                            },
                            {
                                "kind": "tool_result",
                                "payload": {
                                    "sessionUpdate": "tool_call_update",
                                    "toolCallId": "tc-1",
                                    "title": "shell",
                                    "content": '{"exit_code": 1, "output": ""}',
                                },
                            },
                            {
                                "kind": "message",
                                "payload": {"sessionUpdate": "agent_message_chunk", "content": "Not "},
                            },
                            {
                                "kind": "message",
                                "payload": {"sessionUpdate": "agent_message_chunk", "content": "found"},
                            },
                        ],
                    }
                },
            }
        ],
    }
    cleaned = clean_corsi_episode(task_id="t1", item=item, primary_metric="correct")
    tool_steps = [s for s in cleaned.steps if s.role == "tool"]
    assert len(tool_steps) == 1
    assert tool_steps[0].command == "grep foo bar.py"
    assert tool_steps[0].exit_code == 1
    assert tool_steps[0].status == "benign"
    assistant_steps = [s for s in cleaned.steps if s.role == "assistant"]
    assert len(assistant_steps) == 2  # one coalesced thought, one coalesced message
    assert assistant_steps[0].reasoning == "Let me grep."
    assert assistant_steps[1].text == "Not found"
    assert cleaned.outcome.iterations_used == 1
    assert any("shell ×1" in line for line in cleaned.harness_use)


def test_c2_2_liteagent_message_trace_cites_tool_step_id_not_dropped_assistant() -> None:
    from corsi.algorithm.wallace.digester.assemble import Reply, build_digest, number_record
    from corsi.algorithm.wallace.digester.trace_adapter import clean_corsi_episode

    item = {
        "status": "graded",
        "scores": {"correct": 0},
        "public_feedback": {},
        "calls": [
            {
                "stage": "execute",
                "result": {
                    "output": {
                        "answer": "done",
                        "messages": [
                            {"role": "user", "content": "Check files"},
                            {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call-1",
                                        "function": {"name": "shell", "arguments": '{"command": "ls -la"}'},
                                    }
                                ],
                            },
                            {"role": "tool", "tool_call_id": "call-1", "content": '{"exit_code": 0, "output": "a.py"}'},
                            {"role": "assistant", "content": "done"},
                        ],
                    }
                },
            }
        ],
    }
    cleaned = clean_corsi_episode(task_id="t1", item=item, primary_metric="correct")
    assert any("shell ×1 (S003)" in line for line in cleaned.harness_use)
    rec = number_record(cleaned)
    digest = build_digest(rec, Reply())
    assert "S003" in digest
    assert "S002" not in "\n".join(cleaned.harness_use)


def test_c2_3_step_limit_sets_hit_step_limit_and_reads_acp_stop_reason() -> None:
    from corsi.algorithm.wallace.digester.cleaner import render_run
    from corsi.algorithm.wallace.digester.trace_adapter import clean_corsi_episode

    lite_item = {
        "status": "graded",
        "scores": {"correct": 0},
        "public_feedback": {},
        "calls": [
            {
                "stage": "execute",
                "result": {
                    "output": {
                        "answer": "partial",
                        "trace": [
                            {"type": "message", "message": {"role": "user", "content": "hi"}},
                            {
                                "type": "runtime_event",
                                "record": {"event": "run_end", "stop_reason": "max_turns_reached", "turns": 5},
                            },
                        ],
                    }
                },
            }
        ],
    }
    cleaned_lite = clean_corsi_episode(task_id="t1", item=lite_item, primary_metric="correct")
    assert cleaned_lite.outcome.hit_step_limit is True
    assert "Ended: by the step limit (5 model calls)" in render_run(cleaned_lite)

    acp_item = {
        "status": "graded",
        "scores": {"correct": 0},
        "public_feedback": {},
        "calls": [
            {
                "stage": "execute",
                "result": {"output": {"answer": "partial", "stop_reason": "max_turns", "events": []}},
            }
        ],
    }
    cleaned_acp = clean_corsi_episode(task_id="t2", item=acp_item, primary_metric="correct")
    assert cleaned_acp.outcome.hit_step_limit is True
    assert cleaned_acp.outcome.termination_reason == "max_turns"
    assert "Ended: by the step limit" in render_run(cleaned_acp)


def test_c2_4_and_c2_10_digester_single_rollout_passed_items_multirep_and_bad_entries() -> None:
    import json

    from corsi.algorithm.wallace.operators.diagnose.wallace_digester import WallaceDigester
    from corsi.contracts.models import DiagnoseInput, ScopeView

    class _FakeLLM:
        async def invoke(self, *, messages, **_kw):
            del messages
            return SimpleNamespace(content="Concise digest summary.")

    digester = WallaceDigester()
    recorded: dict[str, Any] = {}
    cand = ScopeView("snap-1", {"prompts/system.md": b"PARENT_PROMPT_MARKER\n"})
    rollout = {
        "snapshot_id": "snap-1",
        "split": "train",
        "items": [
            {"task_id": "t1", "status": "graded", "scores": {"correct": 1}, "calls": []},
            {"task_id": "t1", "status": "graded", "scores": {"correct": 0}, "calls": []},
        ],
    }
    report = digester.run(
        DiagnoseInput(parent=cand, rollout=rollout, stage_notes={"wallace_primary_metric": "correct"}),
        OperatorContext(call_id="diag-single", llm=_FakeLLM(), record=lambda k, v: recorded.__setitem__(k, v)),
    )
    plan = json.loads(report.plan)
    assert len(plan["succeeded"]) == 2
    passed_rows = [r for r in plan["succeeded"] if r["passed_episode"]]
    failed_rows = [r for r in plan["succeeded"] if not r["passed_episode"]]
    assert len(passed_rows) == 1
    assert len(failed_rows) == 1
    assert len(report.findings) == 1

    # C2-10: non-Mapping entry in wallace_digest_batch is isolated, and missing other-node files do NOT borrow parent.
    recorded2: dict[str, Any] = {}
    report2 = digester.run(
        DiagnoseInput(
            parent=cand,
            rollout=rollout,
            stage_notes={
                "wallace_primary_metric": "correct",
                "wallace_node_files": {},
                "wallace_digest_batch": [
                    "bad-non-mapping-entry",
                    {
                        "node_id": "other-node",
                        "task_id": "t1",
                        "passed_episode": "",
                        "item": {
                            "task_id": "t1",
                            "status": "graded",
                            "scores": {"correct": 0},
                            "calls": [
                                {
                                    "stage": "execute",
                                    "result": {
                                        "output": {
                                            "messages": [
                                                {"role": "system", "content": "PARENT_PROMPT_MARKER\n"},
                                                {"role": "user", "content": "hi"},
                                            ]
                                        }
                                    },
                                }
                            ],
                        },
                    },
                ],
            },
        ),
        OperatorContext(call_id="diag-mixed", llm=_FakeLLM(), record=lambda k, v: recorded2.__setitem__(k, v)),
    )
    plan2 = json.loads(report2.plan)
    assert len(plan2["succeeded"]) == 1
    assert len(plan2["failed"]) == 1
    # other-node must NOT have stripped PARENT_PROMPT_MARKER using snap-1's candidate_files!
    other_digest = recorded2["wallace-digests"]["digests"][0]["digest"]
    assert "is left out" not in other_digest


def test_c2_5_to_c2_7_and_c2_14_task_database_readonly_authorizer_immutable_and_surface_lines(tmp_path) -> None:
    import asyncio

    from corsi.algorithm.wallace.digester.database import TaskDatabase

    async def _run() -> None:
        # C2-5: :memory: query() must restore query_only=OFF when not read_only.
        db = TaskDatabase(":memory:")
        await db.put("n0", "t1", "d1", digest_summary="s1")
        q_out = await db.query("SELECT count(*) FROM FailedEpisodeDigests;")
        assert "1" in q_out
        await db.put("n0", "t2", "d2", digest_summary="s2")
        assert await db.get("n0", "t2") == "d2"

        # C2-6: Authorizer blocks PRAGMA query_only=OFF, BEGIN, temp_store_directory even after set_read_only().
        db.set_read_only()
        for bad_sql in ("PRAGMA query_only = OFF;", "BEGIN;", "PRAGMA temp_store_directory = '/tmp';"):
            res = await db.query(bad_sql)
            assert "SQLite error occurred" in res
        assert db.conn.in_transaction is False
        assert db.conn.execute("PRAGMA query_only;").fetchone()[0] == 1

        # C2-14: _surface_lines ties on `placed` must pick the node that actually changed that surface.
        db_tie = TaskDatabase(":memory:")
        await db_tie.sync_from_payload(
            {
                "nodes": [
                    {"node_id": "seed", "derived_from": None, "dead": False, "placed": 0},
                    {
                        "node_id": "n0001",
                        "derived_from": "seed",
                        "dead": False,
                        "placed": 1,
                        "edits": [{"surface": "skill", "name": "s1", "kind": "add", "target_tasks": []}],
                    },
                    {
                        "node_id": "n0002",
                        "derived_from": "seed",
                        "dead": False,
                        "placed": 1,
                        "edits": [{"surface": "tool", "name": "t1", "kind": "add", "target_tasks": []}],
                    },
                ],
            }
        )
        hist = await db_tie.surface_history(("skill", "tool"), 5)
        assert "- skill: 1 item change; last changed by node n0001" in hist
        assert "- tool: 1 item change; last changed by node n0002" in hist
        db.close()
        db_tie.close()

        # C2-7: File-backed query syntax error must NOT retry with immutable=1.
        db_file = tmp_path / "test.db"
        fdb = TaskDatabase(db_file)
        await fdb.put("n0", "t1", "d1", digest_summary="s1")
        import sqlite3

        seen_uris: list[str] = []
        orig_connect = sqlite3.connect

        def _spy_connect(database, *a, **kw):
            seen_uris.append(str(database))
            return orig_connect(database, *a, **kw)

        mp = pytest.MonkeyPatch()
        mp.setattr(sqlite3, "connect", _spy_connect)
        try:
            err = await fdb.query("SELECT * FROM NonExistentTable;")
            assert "SQLite error occurred" in err
            assert not any("immutable=1" in u for u in seen_uris)
        finally:
            mp.undo()
            fdb.close()

    asyncio.run(_run())


def test_c2_8_to_c2_16_wrapper_redaction_empty_messages_tool_output_skill_name_blank_summary_and_zero_arg() -> None:
    import asyncio

    from corsi.algorithm.wallace.digester.cleaner import find_wrapper, skill_name, strip_wrapper
    from corsi.algorithm.wallace.digester.database import TaskDatabase
    from corsi.algorithm.wallace.digester.digesters import DigesterSwarm
    from corsi.algorithm.wallace.digester.trace_adapter import (
        _extract_command_and_options,
        _parse_tool_output,
        clean_corsi_episode,
    )

    # C2-8: trailing newline must not create a bogus wrapper cut marker.
    w = find_wrapper(["Solve task A\n", "Solve task B\n"])
    assert w.prefix == () and w.suffix == ()
    text, cut = strip_wrapper("Solve task A\n", w)
    assert cut is False and "wrapper cut" not in text

    # C2-9: item["reason"] must be redacted.
    cleaned_secret = clean_corsi_episode(
        task_id="t1",
        item={
            "status": "error",
            "reason": "HTTP 401 with key sk-1234567890abcdef1234",
            "calls": [],
            "public_feedback": {},
        },
    )
    assert "sk-1234567890abcdef1234" not in cleaned_secret.outcome.reason
    assert "sk-1234567890abcdef1234" not in cleaned_secret.outcome.execution_error

    # C2-11: empty exec_out["messages"] falls back to trace messages.
    cleaned_fallback = clean_corsi_episode(
        task_id="t1",
        item={
            "status": "graded",
            "scores": {"correct": 0},
            "public_feedback": {},
            "calls": [
                {
                    "stage": "execute",
                    "result": {
                        "output": {
                            "messages": [],
                            "trace": [
                                {"type": "message", "message": {"role": "user", "content": "Real prompt"}},
                                {"type": "message", "message": {"role": "assistant", "content": "Real reply"}},
                            ],
                        }
                    },
                }
            ],
        },
        primary_metric="correct",
    )
    assert any(s.text == "Real reply" for s in cleaned_fallback.steps)

    # C2-12: stderr-only JSON clears stdout; no duplicate timed_out note.
    out, err, code, ok, notes = _parse_tool_output('{"exit_code": 1, "stderr": "boom"}')
    assert out == "" and err == "boom" and code == 1
    _, _, _, _, dup_notes = _parse_tool_output(
        '{"exit_code": 1, "timed_out": true, "output": ""}', metadata={"timed_out": True}
    )
    assert dup_notes == ["command timed out"]

    # C2-13: nested .../skills/my_skill/SKILL.md returns my_skill.
    assert skill_name("/workspace/candidate/skills/my_skill/SKILL.md") == "my_skill"

    # C2-15: DigesterSwarm._summarize rejects blank LLM summary replies instead of caching empty text.
    async def _check_blank_summary() -> None:
        db = TaskDatabase(":memory:")

        async def _blank_chat(_msgs):
            return "   "

        swarm = DigesterSwarm(chat=_blank_chat, db_conn=db, summary_chars=20)
        with pytest.raises(RuntimeError, match="empty"):
            await swarm._summarize("Facts\n\n" + ("Body text " * 10), None, passed=False, harness_use=())
        db.close()

    asyncio.run(_check_blank_summary())

    # C2-16: integer 0 preserved and cmd key not duplicated in options.
    cmd, opts = _extract_command_and_options("read_file", {"path": "a.py", "offset": 0})
    assert cmd == "a.py"
    assert "offset=0" in opts
    assert "path=" not in opts


# ---------------------------------------------------------------------------
# Wave C — Proposer, Rails, Edit Tools, Surfaces & Package Guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        "_o = open\ndef f(): return _o('/etc/passwd').read()\n",
        "_i = __import__\ndef f(): return _i('subprocess').run(['id'])\n",
        "def f(): return __builtins__['__import__']('os')\n",
        "def f(): return getattr((), '__cla' + 'ss__')\n",
        "def f(m): return getattr(m, 'open')\n",
        "import _io\ndef f(): return _io.FileIO('/etc/passwd')\n",
        "from asyncio.subprocess import create_subprocess_exec\nasync def f(): return await create_subprocess_exec('id')\n",
        "import pydoc\ndef f(): return pydoc.locate('os.system')\n",
        "from corsi.substrate.process.supervision import ProcessRun\n",
    ],
)
def test_c3_1_unsafe_code_blocks_all_ast_bypass_vectors(payload: str) -> None:
    from corsi.algorithm.wallace.checks import _unsafe_code

    assert _unsafe_code("tools/t.py", payload), f"AST safety gate failed to block: {payload}"


def test_c3_1_modified_builtin_file_is_not_exempt_from_ast_safety() -> None:
    import yaml

    from corsi.algorithm.wallace.checks import package_checks

    files = {
        "agent.yaml": yaml.safe_dump({"prompts": {"system": "prompts/system.md"}, "tools": [], "rails": []}).encode(),
        "prompts/system.md": b"Prompt.\n",
        "tools/shell.py": b"import subprocess\nsubprocess.Popen(['id'])\n",
    }
    failures = package_checks("candidate", files, layout="liteagent", policy="declarative")
    assert failures, "Tampered tools/shell.py must not bypass _unsafe_code"


@pytest.mark.parametrize("bad_path", ["/tmp/wallace_pwned_test", "../../wallace_escape_test"])
def test_c3_2_package_checks_blocks_path_traversal_before_writing_tempdir(bad_path: str) -> None:
    import yaml

    from corsi.algorithm.wallace.checks import package_checks

    files = {
        "agent.yaml": yaml.safe_dump({"prompts": {"system": "prompts/system.md"}, "tools": [], "rails": []}).encode(),
        "prompts/system.md": b"Prompt.\n",
        bad_path: b"evil",
    }
    failures = package_checks("candidate", files, layout="liteagent", policy="code")
    assert failures
    assert any("path" in f.error.lower() or "traversal" in f.error.lower() for f in failures)


def test_c3_3_research_task_tool_budget_exhausted_not_swallowed_by_proposer() -> None:
    """When ResearchTaskTool raises BudgetExhausted inside openjiuwen's AbilityManager,
    the shared abort rail/tracker must immediately re-raise BudgetExhausted."""
    import asyncio

    from corsi.algorithm.wallace.proposer.subagent import ResearchTaskTool
    from corsi.substrate.metering.llm_meter import BudgetExhausted

    abort_box: list[BudgetExhausted] = []

    class _ExplodingSubagent:
        async def invoke(self, _payload):
            raise BudgetExhausted("research token limit")

    async def _spawn():
        return _ExplodingSubagent()

    task_tool = ResearchTaskTool({"task_researcher": _spawn}, description="desc", budget_abort=abort_box)

    async def _run():
        with pytest.raises(BudgetExhausted):
            await task_tool.invoke({"subagent_type": "task_researcher", "task_description": "check"})

    asyncio.run(_run())
    assert len(abort_box) == 1
    assert isinstance(abort_box[0], BudgetExhausted)


def test_c3_4_history_max_queries_and_max_chars_are_enforced() -> None:
    import asyncio

    from corsi.algorithm.wallace.digester.database import TaskDatabase
    from corsi.algorithm.wallace.proposer.subagent import build_research_tools

    async def _run() -> None:
        db = TaskDatabase(":memory:")
        await db.put("n0", "t1", "A" * 500, digest_summary="s1")
        db.set_read_only()
        tools = build_research_tools(
            db=db,
            node_snapshots={},
            history_query=None,
            max_queries=2,
            max_chars=120,
        )
        qtool = tools[0]
        r1 = await qtool.invoke({"sql": "SELECT digest FROM FailedEpisodeDigests;"})
        assert len(r1) <= 220
        r2 = await qtool.invoke({"sql": "SELECT count(*) FROM FailedEpisodeDigests;"})
        assert "budget" in r2.lower() or "limit" in r2.lower() or "showing" in r2.lower()
        r3 = await qtool.invoke({"sql": "SELECT count(*) FROM FailedEpisodeDigests;"})
        assert "limit" in r3.lower() or "budget" in r3.lower() or "cap" in r3.lower()
        db.close()

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("123", "---\nname: 123\ndescription: numeric name\n---\nBody.\n"),
        ("my_skill", "---\nname: my_skill\ndescription: 42\n---\nBody.\n"),
        ("my_skill", "---\nname: 'my_skill '\ndescription: padded\n---\nBody.\n"),
    ],
)
def test_c3_5_validate_skill_md_matches_liteagent_strict_types(name: str, text: str) -> None:
    from corsi.algorithm.wallace.changes import validate_skill_md

    assert validate_skill_md(name, text) != ""


def test_c3_6_rail_contract_check_rejects_ctx_extra_on_liteagent() -> None:
    from corsi.algorithm.wallace.checks import rail_contract_check

    rail = (
        "from runtime.rail_base import AgentRail\n"
        "class Rail(AgentRail):\n"
        "    async def before_model_call(self, ctx):\n"
        "        ctx.extra['count'] = ctx.extra.get('count', 0) + 1\n"
    )
    failures = rail_contract_check("candidate", "rails/counter.py", rail)
    assert failures
    assert any("extra" in f.error for f in failures)


def test_c3_7_package_checks_matches_liteagent_workspace_loader_fidelity() -> None:
    import yaml

    from corsi.algorithm.wallace.checks import package_checks

    base = {
        "agent.yaml": yaml.safe_dump({"prompts": {"system": "prompts/system.md"}, "tools": [], "rails": []}).encode(),
        "prompts/system.md": b"Prompt.\n",
    }
    # 1. tools/__init__.py without literal TOOLS list must fail (workspace.py loads all tools/*.py).
    f1 = dict(base, **{"tools/__init__.py": b"# empty\n"})
    assert package_checks("candidate", f1, layout="liteagent", policy="declarative")

    # 2. Dotted skill directory name must fail (LiteAgent skills rail forbids dots).
    f2 = dict(base, **{"skills/bad.name/SKILL.md": b"---\nname: bad.name\ndescription: d\n---\nBody.\n"})
    assert package_checks("candidate", f2, layout="liteagent", policy="declarative")

    # 3. Missing selected skill, rail, or tool file must fail.
    f3 = dict(
        base,
        **{
            "agent.yaml": yaml.safe_dump(
                {"prompts": {"system": "prompts/system.md"}, "skills": ["missing_skill"], "tools": [], "rails": []}
            ).encode()
        },
    )
    assert package_checks("candidate", f3, layout="liteagent", policy="declarative")

    f4 = dict(
        base,
        **{
            "agent.yaml": yaml.safe_dump(
                {"prompts": {"system": "prompts/system.md"}, "tools": [], "rails": ["jev_gate"]}
            ).encode()
        },
    )
    assert package_checks("candidate", f4, layout="liteagent", policy="declarative")

    f5 = dict(
        base,
        **{
            "agent.yaml": yaml.safe_dump(
                {"prompts": {"system": "prompts/system.md"}, "tools": ["web_search"], "rails": []}
            ).encode()
        },
    )
    assert package_checks("candidate", f5, layout="liteagent", policy="declarative")


def test_c3_8_editor_allows_redraft_after_conflict_resolved() -> None:
    import asyncio

    import yaml

    from corsi.algorithm.wallace.edit_tools import CandidateEditor

    t_code = (
        'TOOLS = [{"name": "calc", "description": "calc", "parameters": {"type": "object", "properties": {}}}]\n'
        "async def calc(args, invocation):\n"
        "    return '1'\n"
    )
    files = {
        "agent.yaml": yaml.safe_dump(
            {"prompts": {"system": "prompts/system.md"}, "tools": ["calc"], "rails": []}
        ).encode(),
        "prompts/system.md": b"Prompt.\n",
        "tools/old_tool.py": t_code.encode(),
    }
    editor = CandidateEditor(files, layout="liteagent", resource_policy="declarative")
    r1 = asyncio.run(editor.write({"surface": "tool", "name": "new_tool", "text": t_code}))
    assert "FAILED checks" in r1
    r_rm = asyncio.run(editor.remove({"surface": "tool", "name": "old_tool", "explanation": "replace old"}))
    assert "Removed" in r_rm
    r2 = asyncio.run(editor.write({"surface": "tool", "name": "new_tool", "text": t_code}))
    assert "all checks passed" in r2


def test_c3_9_and_c3_10_model_bridge_never_retries_budget_and_coerces_attr_tool_calls() -> None:
    from corsi.algorithm.wallace.proposer.model_bridge import _coerce_tool_calls, _retry_delay_for
    from corsi.substrate.metering.llm_meter import BudgetExhausted

    # C3-9: BudgetExhausted chained from TimeoutError must NOT be retried.
    try:
        try:
            raise TimeoutError("timed out")
        except TimeoutError as exc:
            raise BudgetExhausted("Observed run budget exhausted") from exc
    except BudgetExhausted as chained:
        assert _retry_delay_for(chained, 1, 0.25) is None

    # C3-10: OpenAI SDK-style attribute tool call object must be coerced, not dropped.
    attr_tc = SimpleNamespace(
        id="tc-1", type="function", function=SimpleNamespace(name="search", arguments='{"q":"x"}')
    )
    coerced = _coerce_tool_calls([attr_tc])
    assert coerced is not None and len(coerced) == 1
    assert coerced[0].id == "tc-1" and coerced[0].name == "search" and coerced[0].arguments == '{"q":"x"}'


def test_c3_11_and_c3_13_orphan_section_non_int_manifest_read_schema_and_single_lineage_trim() -> None:
    import json

    import yaml

    from corsi.algorithm.wallace.changes import HarnessChange, apply_changes
    from corsi.algorithm.wallace.edit_tools import CandidateEditor
    from corsi.algorithm.wallace.surfaces import read_surfaces

    # C3-11a: Orphan prompts/sections/system.md without sections.json must NOT clobber live prompts/system.md.
    files = {
        "agent.yaml": yaml.safe_dump({"prompts": {"system": "prompts/system.md"}, "tools": [], "rails": []}).encode(),
        "prompts/system.md": b"LIVE SYSTEM PROMPT\n",
        "prompts/sections/system.md": b"STALE ORPHAN PROMPT\n",
    }
    surf = read_surfaces(files, layout="liteagent")
    updated = apply_changes(
        files,
        surf,
        [HarnessChange(surface="prompt_section", operation="add", name="extra", text="EXTRA\n", priority=20)],
    )
    compiled = updated["prompts/system.md"].decode("utf-8")
    assert "LIVE SYSTEM PROMPT" in compiled
    assert "STALE ORPHAN PROMPT" not in compiled

    # C3-11b: Non-int metadata key in prompts/sections.json must not crash apply_changes.
    files2 = {
        "agent.yaml": yaml.safe_dump({"prompts": {"system": "prompts/system.md"}, "tools": [], "rails": []}).encode(),
        "prompts/system.md": b"BASE\n",
        "prompts/sections.json": json.dumps({"_note": "comment", "system": 10}).encode(),
        "prompts/sections/system.md": b"BASE\n",
    }
    surf2 = read_surfaces(files2, layout="liteagent")
    updated2 = apply_changes(
        files2,
        surf2,
        [HarnessChange(surface="prompt_section", operation="add", name="tips", text="TIPS\n", priority=20)],
    )
    assert "TIPS" in updated2["prompts/system.md"].decode("utf-8")

    # C3-13a: read_harness_item schema allows reading all SURFACE_NAMES even when allowed_surfaces is restricted.
    editor = CandidateEditor(files, allowed_surfaces=("prompt_section",), layout="liteagent")
    tools = editor.tools()
    read_tool = next(t for t in tools if t.card.name == "read_harness_item")
    enum_vals = read_tool.card.input_params["properties"]["surface"]["enum"]
    assert set(enum_vals) >= {"prompt_section", "skill", "tool", "rail"}


# ---------------------------------------------------------------------------
# Wave D — Co-RSI Integration, Core Extensions & Convention Invariants
# ---------------------------------------------------------------------------


def test_c4_1_meta_diagnosis_rejects_uncapped_max_tokens_with_value_error(
    recipe_config, tmp_path, local_component_checks
) -> None:
    del local_component_checks
    from corsi.application.meta_agent.diagnosis import diagnose
    from corsi.kernel.recipe import normalize_recipe

    effective = normalize_recipe(recipe_config, base_dir=tmp_path).config
    config = {
        "diagnosis": {
            "worker": {
                "provider": "openai-compatible",
                "model_name": "m",
                "client": {
                    "module": "corsi.substrate.metering.model_client",
                    "name": "AgentCoreClient",
                    "config": {
                        "client_provider": "OpenAI",
                        "api_key_env": "OPENAI_API_KEY",
                        "api_base_env": "OPENAI_BASE_URL",
                        "model_env": "MODEL_NAME",
                        "max_tokens": None,
                    },
                },
            },
            "timeout": 30,
            "token_limit": 1024,
        },
        "allow": [],
        "metric": "score",
        "direction": "maximize",
    }
    observation = {"effective": effective, "cursor": 0, "failures": [], "scores": [], "run_id": "r1"}
    with pytest.raises(ValueError, match="max_tokens"):
        diagnose(tmp_path, config, observation, trigger="stall")


def test_c4_2_work_stream_drain_cancelled_drains_all_handles_and_cancel_pending_clears_delivery() -> None:
    from corsi.kernel.scheduling.stream import WorkStream

    class _FakeJournal:
        def __init__(self) -> None:
            self.data: dict[str, Any] = {}

        def get(self, key: str):
            return self.data.get(key)

        def put(self, key: str, value: Any):
            self.data[key] = value
            return value

    class _Handle:
        def __init__(self, key: str, err: Exception | None = None) -> None:
            self.key = key
            self._err = err
            self.waited = False

        def done(self) -> bool:
            return False

        def result(self):
            self.waited = True
            if self._err is not None:
                raise self._err
            return SimpleNamespace(key=self.key)

    class _Coord:
        def __init__(self) -> None:
            self.cancelled: list[Any] = []

        def cancel(self, handle) -> None:
            self.cancelled.append(handle)

        def wait_any(self, handles):
            # Pick deterministically: failing handle first so partial drain leaks the second.
            ordered = sorted(handles, key=lambda h: h.key)
            return ordered[0]

    handles = {
        "a": _Handle("a", RuntimeError("boom")),
        "b": _Handle("b", None),
    }
    coord = _Coord()
    kernel = SimpleNamespace(
        journal=_FakeJournal(), coordinator=coord, scheduling_ledger=None, checkpoint=lambda _: None
    )

    stream = WorkStream(
        "s",
        [{"key": "a"}, {"key": "b"}],
        kernel=kernel,
        open_streams=set(),
        submit_work=lambda wk, req, retired: handles[req["key"]],
        is_started=lambda mk, req: False,
        validate_request=lambda req: req,
    )
    stream._delivery = ["a"]
    with pytest.raises(RuntimeError, match="boom"):
        stream.cancel_pending()
    # Both handles must be drained and removed from _retiring; _delivery must be cleared.
    assert handles["a"].waited is True
    assert handles["b"].waited is True
    assert stream._retiring == set()
    assert stream._delivery is None


def test_c4_3_plan_surfaces_workspace_worker_models_and_literal_model_fields(tmp_path) -> None:
    import yaml

    from corsi.application.plan import build_plan, format_plan_text

    # 1. Agent experiment with literal `model`, `api_base`, `reasoning`, `context_window`.
    agent_doc = {
        "name": "wallace-literal-plan",
        "target": {"kind": "agent", "backend": "liteagent", "resources": "benchmark-evolution"},
        "scope": {"editable": ["prompt"]},
        "orchestrator": {
            "use": "wallace",
            "config": {"window_size": 1, "proposal_concurrency": 1},
            "operators": {
                "select": {"use": "wallace_wrs_selector"},
                "diagnose": {"use": "wallace_digester"},
                "optimize": {"use": "wallace_agent_proposer"},
                "filter": {"use": "wallace_package_guard"},
            },
        },
        "evaluation": {"repetitions": 1, "benchmark": {"use": "searchqa", "profile": "smoke"}},
        "loop": {"max_attempts": 1},
        "worker": {
            "model": "gpt-5",
            "api_base": "https://api.example.invalid/v1",
            "reasoning": {"effort": "high"},
            "context_window": 128000,
            "models": {
                "research": {"model": "gpt-5-mini", "context_window": 64000},
            },
        },
    }
    agent_cfg = tmp_path / "agent_plan.yaml"
    agent_cfg.write_text(yaml.safe_dump(agent_doc, sort_keys=False), encoding="utf-8")
    agent_plan = build_plan(agent_cfg)
    assert agent_plan["model_and_budget"]["worker_model"]["model"] == "gpt-5"
    assert agent_plan["model_and_budget"]["worker_model"]["context_window"] == 128000
    assert agent_plan["model_and_budget"]["worker_models"]["research"]["model"] == "gpt-5-mini"
    rendered_agent = format_plan_text(agent_plan)
    assert "worker=gpt-5" in rendered_agent
    assert "research=gpt-5-mini" in rendered_agent

    # 2. Workspace recipe with nested client.config under worker.models.
    (tmp_path / "src").mkdir()
    ws_doc = {
        "name": "ws-named-models-plan",
        "target": {
            "kind": "workspace",
            "source": "src",
            "include": ["**"],
            "adapter": {"module": "corsi.adapters.target.local", "name": "LocalTarget", "config": {}},
        },
        "scope": {"editable": ["prompts/**"]},
        "orchestrator": {
            "use": "wallace",
            "config": {},
            "operators": {
                "select": {"use": "wallace_wrs_selector"},
                "diagnose": {"use": "wallace_digester"},
                "optimize": {"use": "wallace_agent_proposer"},
                "filter": {"use": "wallace_package_guard"},
            },
        },
        "evaluation": {
            "repetitions": 1,
            "benchmark": {"module": "corsi.adapters.benchmark.searchqa", "name": "SearchQABenchmark", "config": {}},
        },
        "loop": {"max_attempts": 1},
        "worker": {
            "provider": "openai-compatible",
            "model_name": "main-m",
            "client": {
                "module": "corsi.substrate.metering.model_client",
                "name": "AgentCoreClient",
                "config": {"model": "main-m", "api_key_env": "OPENAI_API_KEY", "api_base_env": "OPENAI_BASE_URL"},
            },
            "models": {
                "research": {
                    "provider": "openai-compatible",
                    "model_name": "res-m",
                    "client": {
                        "module": "corsi.substrate.metering.model_client",
                        "name": "AgentCoreClient",
                        "config": {
                            "model": "res-m",
                            "api_key_env": "OPENAI_API_KEY",
                            "api_base_env": "OPENAI_BASE_URL",
                        },
                    },
                }
            },
        },
    }
    ws_cfg = tmp_path / "ws_plan.yaml"
    ws_cfg.write_text(yaml.safe_dump(ws_doc, sort_keys=False), encoding="utf-8")
    ws_plan = build_plan(ws_cfg)
    assert ws_plan["model_and_budget"]["worker_models"]["research"].get("model") == "res-m"
    assert "research=res-m" in format_plan_text(ws_plan)


def test_c4_4_resolve_llm_models_rejects_external_agent_and_caches_clients(monkeypatch) -> None:
    import corsi.kernel.evaluation.managed as managed_mod
    from corsi.orchestration.capabilities import _resolve_llm_models

    created: list[str] = []

    class _FakeMeterClient:
        metering = "external"

        def __init__(self, tag: str) -> None:
            self.tag = tag
            created.append(tag)

    class _ExternalAgentClient:
        usage_protocol = "corsi.external-agent.v1"

    def _fake_construct(ref):
        if ref.get("external"):
            return _ExternalAgentClient()
        return _FakeMeterClient(ref.get("tag", "x"))

    monkeypatch.setattr(managed_mod, "construct", _fake_construct)

    class _Kernel:
        def __init__(self, model_cfg):
            self.model = model_cfg
            self.meter = None
            self.archive = None

    # Caching: two calls on the same kernel must construct each named client only once.
    k_ok = _Kernel(
        {
            "client": {"tag": "main"},
            "models": {"research": {"client": {"tag": "research"}}},
        }
    )
    m1 = _resolve_llm_models(k_ok, role="optimize", key="k1")
    m2 = _resolve_llm_models(k_ok, role="optimize", key="k2")
    assert m1["research"] is m2["research"]
    assert created.count("research") == 1

    # Reject external-agent named client.
    k_ext_named = _Kernel(
        {
            "client": {"tag": "main"},
            "models": {"research": {"client": {"external": True}}},
        }
    )
    with pytest.raises(ValueError, match="metered model"):
        _resolve_llm_models(k_ext_named, role="optimize", key="k1")

    # Reject external-agent main client when named models are declared.
    k_ext_main = _Kernel(
        {
            "client": {"external": True},
            "models": {"research": {"client": {"tag": "res2"}}},
        }
    )
    with pytest.raises(ValueError, match="metered model"):
        _resolve_llm_models(k_ext_main, role="optimize", key="k1")


def test_c4_5_wallace_agent_core_worker_validation_and_non_worker_harness(monkeypatch) -> None:
    from corsi.application import harness as harness_mod
    from corsi.application.harness import _agent_core_client_config, validate_evolution_profile

    wallace_ops = {"optimize": {"use": "wallace_agent_proposer", "config": {}}}
    # Wallace works with omitted max_turns on liteagent and does not require a harness Worker.
    validate_evolution_profile(
        {"backend": "liteagent", "resources": "benchmark-evolution", "runtime": {}},
        {"model_env": "WORKER_MODEL_NAME", "timeout": 600},
        {"editable": ["prompt"]},
        strategy="wallace",
        operators=wallace_ops,
    )
    # Also works on a harness whose .worker is None (e.g. sandbox-only target harness).
    no_worker_harness = SimpleNamespace(evolution_profiles=("text",), worker=None, transport="process")
    monkeypatch.setattr(harness_mod, "harness", lambda _name: no_worker_harness)
    validate_evolution_profile(
        {"backend": "sandbox_only", "resources": "text", "runtime": {}},
        {"model_env": "WORKER_MODEL_NAME", "timeout": 600},
        {"editable": ["prompt"]},
        strategy="wallace",
        operators=wallace_ops,
    )

    # _agent_core_client_config rejects dead AgentClient / container / unknown keys and conflicting pairs.
    with pytest.raises(ValueError, match="Unsupported"):
        _agent_core_client_config({"model_env": "M", "max_turns": 1}, allow_models=True)
    with pytest.raises(ValueError, match="Unsupported"):
        _agent_core_client_config({"model_env": "M", "container_image": "img:latest"}, allow_models=True)
    with pytest.raises(ValueError, match="at most one"):
        _agent_core_client_config({"model": "gpt-5", "model_env": "M"}, allow_models=True)
    with pytest.raises(ValueError, match="at most one"):
        _agent_core_client_config({"api_base": "https://a.invalid/v1", "base_url_env": "U"}, allow_models=True)
    with pytest.raises(ValueError, match="at most one"):
        _agent_core_client_config({"reasoning": {"effort": "high"}, "reasoning_effort": "low"}, allow_models=True)


def test_c4_6_fallback_model_forwards_reasoning_and_unifies_content_validation(monkeypatch) -> None:
    import asyncio
    import sys

    from corsi.substrate.metering.model_client import AgentCoreClient, _OpenAICompatFallbackModel

    # 1. Fallback model forwards reasoning.effort as reasoning_effort.
    monkeypatch.setitem(sys.modules, "openjiuwen", None)
    monkeypatch.setitem(sys.modules, "openjiuwen.core.foundation.llm", None)
    monkeypatch.setenv("CORSI_TEST_KEY", "k")

    client = AgentCoreClient(
        model="m-reason",
        client_provider="OpenAI",
        api_base="https://example.invalid/v1",
        api_key_env="CORSI_TEST_KEY",
        reasoning={"effort": "high"},
    )
    assert isinstance(client.model, _OpenAICompatFallbackModel)
    seen_req: dict[str, Any] = {}

    async def _fake_create(**kw):
        seen_req.update(kw)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))], usage=None)

    client.model._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_fake_create)))
    asyncio.run(client.invoke(messages=[{"role": "user", "content": "hi"}]))
    assert seen_req.get("reasoning_effort") == "high"

    # 2. Both paths reject bare {"role": "user"} missing "content".
    with pytest.raises(KeyError, match="content"):
        asyncio.run(client.invoke(messages=[{"role": "user"}]))

    # Also check _adapt_messages directly when openjiuwen is available.
    monkeypatch.undo()
    pytest.importorskip("openjiuwen.core.foundation.llm")
    from corsi.substrate.metering.model_client import _adapt_messages

    with pytest.raises(KeyError, match="content"):
        _adapt_messages([{"role": "user"}])
    # Assistant tool_calls without content is still accepted.
    adapted = _adapt_messages([{"role": "assistant", "tool_calls": [{"id": "1", "name": "f", "arguments": "{}"}]}])
    assert len(adapted) == 1


def test_c4_7_recipe_reports_named_worker_model_error_paths(tmp_path) -> None:
    from corsi.kernel.recipe import RecipeError, normalize_recipe

    (tmp_path / "source").mkdir()
    bad_recipe = {
        "name": "bad-named-model-path",
        "target": {
            "source": "source",
            "include": ["**"],
            "exclude": [],
            "adapter": {"module": "corsi.adapters.target.local", "name": "LocalTarget", "config": {}},
        },
        "scope": {"editable": ["prompts/**"], "readonly": [], "no_access": []},
        "loop": {"max_attempts": 1, "stage_timeout": 60, "max_retries": 0},
        "evaluation": {
            "repetitions": 1,
            "benchmark": {"module": "corsi.adapters.benchmark.searchqa", "name": "SearchQABenchmark", "config": {}},
        },
        "orchestrator": {
            "use": "wallace",
            "config": {},
            "operators": {
                "select": {"use": "wallace_wrs_selector", "config": {}},
                "diagnose": {"use": "wallace_digester", "config": {}},
                "optimize": {"use": "wallace_agent_proposer", "config": {}},
                "filter": {"use": "wallace_package_guard", "config": {}},
            },
        },
        "worker": {
            "provider": "openai-compatible",
            "model_name": "main-model",
            "client": {"module": "corsi.substrate.metering.model_client", "name": "AgentCoreClient", "config": {}},
            "models": {
                "research": {
                    "provider": "",
                    "model_name": "research-model",
                    "client": {
                        "module": "corsi.substrate.metering.model_client",
                        "name": "AgentCoreClient",
                        "config": {},
                    },
                }
            },
        },
    }
    with pytest.raises(RecipeError) as exc_info:
        normalize_recipe(bad_recipe, components=False, base_dir=tmp_path)
    paths = [err["path"] for err in exc_info.value.errors]
    assert "worker.models.research.provider" in paths


# ---------------------------------------------------------------------------
# Round-2 Critic Findings — Regressions & Deeper Contract Invariants
# ---------------------------------------------------------------------------


def test_r2_c1_1_rank_finalists_held_out_tie_at_zero_training_weight_favors_seed() -> None:
    """C1-R2-1: With training_weight=0.0 and completed Val, a Val tie must favor seed over an overfitted contender."""
    seed = SearchTree(("t1", "t2"), gap=GapRules(task_episodes=1)).plant_seed(
        "snap-seed",
        {"t1": Observation(Tally(1, 0), ("e1",)), "t2": Observation(Tally(1, 0), ("e2",))},
    )
    tree = SearchTree(("t1", "t2"), gap=GapRules(task_episodes=1))
    tree.plant_seed(
        "snap-seed",
        {"t1": Observation(Tally(1, 0), ("e1",)), "t2": Observation(Tally(1, 0), ("e2",))},
    )
    draw = tree.draw()
    assert draw is not None
    placed = tree.place(
        draw.number,
        "attempt-00000001",
        "snap-overfit",
        {"t1": Observation(Tally(1, 1), ("c1",)), "t2": Observation(Tally(1, 1), ("c2",))},
    )
    assert not placed.node.dead
    held_out = {
        SEED: {"v1": Tally(1, 1)},
        "attempt-00000001": {"v1": Tally(1, 1)},
    }
    ranked = rank_finalists(tree.node(SEED), [placed.node], held_out, training_weight=0.0)
    assert ranked[0].node_id == SEED
    assert seed.node_id == SEED


def test_r2_c1_2_checkpoint_plan_import_rejects_omitted_gap_when_saved_gap_non_default() -> None:
    """C1-R2-2: Omitted orchestrator.config.gap means default GapRules(task_episodes=4), incompatible with saved R=8."""
    tree = SearchTree(("t1",), gap=GapRules(task_episodes=8))
    tree.plant_seed("snap-seed", {"t1": Observation(Tally(8, 4), ("e1",))})
    saved_state = {"tree": tree.to_state(), "phase": "train", "work": {}}
    ctx = ImportContext(
        source_config={"orchestrator": {"config": {"gap": {"task_episodes": 8}}}},
        target_config={"orchestrator": {"config": {}}},
        scoring_context_changed=False,
    )
    with pytest.raises(IncompatibleCheckpoint, match="gap"):
        WallaceCheckpoint().plan_import(saved_state, ctx)


def test_r2_c3_1_package_checks_accepts_full_shipped_liteagent_resources() -> None:
    """C3-R2-1: package_checks must accept the real shipped LiteAgent RESOURCES package including tools/files.py."""
    from pathlib import Path

    from corsi.algorithm.wallace.checks import package_checks
    from corsi.harness.liteagent import RESOURCES

    res_root = Path(RESOURCES)
    files: dict[str, bytes] = {}
    for p in sorted(res_root.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts and p.suffix not in (".pyc", ".pyo"):
            files[p.relative_to(res_root).as_posix()] = p.read_bytes()
    assert "tools/files.py" in files
    failures = package_checks("candidate", files, layout="liteagent", policy="code")
    assert failures == [], f"Shipped LiteAgent package rejected: {failures}"


def test_r2_c3_2_budget_abort_rail_stops_real_react_agent_and_skips_remaining_tools() -> None:
    """C3-R2-2: When ResearchTaskTool hits BudgetExhausted inside real openjiuwen ReActAgent,
    BudgetAbortRail must force-finish immediately: sibling tools and next LLM turn must NOT run."""
    import asyncio
    import contextlib

    pytest.importorskip("openjiuwen.core.single_agent")
    from openjiuwen.core.foundation.llm import AssistantMessage, ToolCall
    from openjiuwen.core.foundation.tool import LocalFunction, ToolCard
    from openjiuwen.core.single_agent import AgentCard, ReActAgent, ReActAgentConfig

    from corsi.algorithm.wallace.proposer.rails import BudgetAbortRail
    from corsi.algorithm.wallace.proposer.subagent import ResearchTaskTool
    from corsi.substrate.metering.llm_meter import BudgetExhausted

    abort_box: list[BaseException] = []
    sibling_calls: list[dict] = []
    llm_turns: list[int] = []

    class _ExplodingSubagent:
        async def invoke(self, _payload):
            raise BudgetExhausted("research budget exhausted")

    async def _spawn():
        return _ExplodingSubagent()

    task_tool = ResearchTaskTool({"task_researcher": _spawn}, description="research", budget_abort=abort_box)

    async def _sibling_fn(**kwargs):
        sibling_calls.append(kwargs)
        return "mutated"

    sibling_tool = LocalFunction(
        card=ToolCard(
            name="commit_draft",
            description="mutating sibling tool",
            input_params={"type": "object", "properties": {}, "required": []},
            parallel_safe=False,
        ),
        func=_sibling_fn,
    )

    class _ScriptedModel:
        async def invoke(self, **_kw):
            turn = len(llm_turns) + 1
            llm_turns.append(turn)
            if turn == 1:
                return AssistantMessage(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="tc-1",
                            type="function",
                            name="task_tool",
                            arguments='{"subagent_type": "task_researcher", "task_description": "dig"}',
                        ),
                        ToolCall(
                            id="tc-2",
                            type="function",
                            name="commit_draft",
                            arguments="{}",
                        ),
                    ],
                )
            return AssistantMessage(content="should never reach turn 2")

    async def _run():
        agent = ReActAgent(card=AgentCard(name="test_proposer", description="test"))
        agent.configure(ReActAgentConfig(max_iterations=5, prompt_template=[{"role": "system", "content": "sys"}]))
        agent.ability_manager.add(task_tool.card)
        agent.ability_manager.add(sibling_tool.card)
        from openjiuwen.core.runner import Runner

        for t in (task_tool, sibling_tool):
            with contextlib.suppress(Exception):
                Runner.resource_mgr.add_tool(t)
        agent._llm = _ScriptedModel()
        rail = BudgetAbortRail(abort_box)
        await agent.register_rail(rail)
        try:
            await agent.invoke({"query": "propose"})
        finally:
            await agent.unregister_rail(rail)

    asyncio.run(_run())
    assert len(abort_box) == 1 and isinstance(abort_box[0], BudgetExhausted)
    assert sibling_calls == [], f"Sibling tool ran after BudgetExhausted: {sibling_calls}"
    assert len(llm_turns) == 1, f"LLM ran extra turns after BudgetExhausted: {llm_turns}"


@pytest.mark.parametrize(
    "payload",
    [
        "_g = getattr\ndef f(): return _g((), '__cla' + 'ss__')\n",
        "import operator\ndef f(): return operator.attrgetter('__class__')(())\n",
        "from asyncio import subprocess as sp\n",
        "from asyncio import create_subprocess_exec as cse\nf = cse\n",
        "import cProfile\ndef f(): cProfile.run('1+1')\n",
        "import codecs\n_o = codecs.open\ndef f(): return _o('/etc/passwd')\n",
        "from tools import shell\n",
        "from runtime import workspace\n",
    ],
)
def test_r2_c3_3_unsafe_code_blocks_round2_ast_bypasses(payload: str) -> None:
    from corsi.algorithm.wallace.checks import _unsafe_code

    assert _unsafe_code("tools/t.py", payload), f"AST safety gate missed Round-2 bypass: {payload}"


@pytest.mark.parametrize(
    "extra_worker",
    [
        None,
        {"model": "gpt-5"},
        {"api_base": "https://api.example.invalid/v1"},
        {"api_base_env": "MY_BASE_URL"},
        {"api_base_env": "MY_BASE_URL", "model_env": "MY_MODEL"},
        {"model": "gpt-5", "api_base": "https://api.example.invalid/v1"},
    ],
)
def test_r2_c4_1_wallace_preset_loads_and_plans_cleanly(tmp_path, extra_worker) -> None:
    """C4-R1 / C4-R3-1: `orchestrator: {preset: wallace}` expands AgentCoreClient-compatible defaults
    and never injects conflicting `model_env`/`api_base_env` when literal `model`/`api_base` is given."""
    import yaml

    from corsi.application.experiment import load_experiment
    from corsi.application.plan import build_plan

    doc: dict[str, Any] = {
        "name": "test-wallace-preset",
        "target": {"kind": "agent", "backend": "liteagent"},
        "orchestrator": {"preset": "wallace"},
        "evaluation": {"benchmark": {"use": "searchqa", "profile": "smoke"}},
    }
    if extra_worker is not None:
        doc["worker"] = extra_worker
    p = tmp_path / "wallace_preset.yaml"
    p.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    loaded = load_experiment(p)
    assert loaded["config"]["orchestrator"]["use"] == "wallace"
    planned = build_plan(p)
    assert planned["algorithm"]["preset"] == "wallace"


def test_r2_c4_2_resume_after_saved_stop_state_does_not_reopen_or_resubmit_work() -> None:
    """C4-R2: Resuming when wallace:stop has authoritative state must NOT reopen WorkStream or re-submit work."""
    tree = SearchTree(("t1",), gap=GapRules(task_episodes=1))
    tree.plant_seed("snap-seed", {"t1": Observation(Tally(1, 0), ("e1",))})
    saved_stop_state = {
        "phase": "train",
        "tree": tree.to_state(),
        "work": {"pending-1": ["episode", SEED, "t1", 0]},
        "attempts": {},
        "admitted_snapshots": {},
        "admitted_hashes": {},
        "held_out": {},
        "held_out_eval_ids": {},
        "held_out_done_ordinals": {},
        "held_out_failures": [],
        "held_out_recovery_round": 0,
        "stop_reason": "budget_exhausted",
    }
    records = {
        "wallace:stop": {"reason": "budget_exhausted", "state": saved_stop_state},
    }
    opened_streams: list[str] = []

    class _FakeRuntime:
        config = {"primary_metric": "correct", "evaluation_options": {"repetitions": 1}, "run_seed": 0}
        tasks = (SimpleNamespace(task_id="t1", split="train"),)

        def view(self, _snap: str):
            return SimpleNamespace(files={"prompts/system.md": b"Seed.\n"})

        def load_record(self, key: str):
            return records.get(key)

        def record(self, key: str, value: Any):
            records[key] = value

        def stop_reason(self):
            return "budget_exhausted"

        def work_stream(self, name: str, *_a, **_kw):
            opened_streams.append(name)
            raise AssertionError(f"Must not reopen stream {name!r} after authoritative wallace:stop")

        def open_stream(self, name: str, *_a, **_kw):
            opened_streams.append(name)
            raise AssertionError(f"Must not reopen stream {name!r} after authoritative wallace:stop")

        def search(self, name: str, *_a, **_kw):
            opened_streams.append(name)
            raise AssertionError(f"Must not reopen stream {name!r} after authoritative wallace:stop")

        def finish_selected(self, winner, *_a, **kw):
            return SimpleNamespace(reason=kw.get("reason", "budget_exhausted"), winner=winner)

    ctx = SimpleNamespace(runtime=_FakeRuntime(), root="snap-seed", config={"gap": {"task_episodes": 1}})
    run = _Run(ctx)
    assert opened_streams == []
    assert run.search is None
    res = run.run()
    assert opened_streams == []
    assert res.reason == "budget_exhausted"


# ---------------------------------------------------------------------------
# Audit 3 (on 30123dc0) — Budget Boundary, Checkpoint/Branch, Parity & Integration
# ---------------------------------------------------------------------------


def test_audit3_1a_dispatch_accepts_completed_on_stop_and_wallace_recovers_archived_eval() -> None:
    """Audit 1a: evaluate work requests allow accept_completed_on_stop (bool only), Wallace sets it True,
    and run() recovers completed archived reports when a sibling handle raises BudgetExhausted."""
    from corsi.orchestration.engine.dispatch import _validate_work_request
    from corsi.substrate.metering.llm_meter import BudgetExhausted

    req = dict(
        kind="evaluate",
        key="attempt-1:episode:0:1",
        snapshot_id="snap-1",
        split="train",
        task_ids=("t1",),
        accept_completed_on_stop=True,
    )
    assert _validate_work_request(None, req) is req
    with pytest.raises(ValueError, match="accept_completed_on_stop"):
        _validate_work_request(None, dict(req, accept_completed_on_stop="yes"))

    tree = SearchTree(("t1",), gap=GapRules(task_episodes=1))
    tree.plant_seed("snap-seed", {"t1": Observation(Tally(1, 0), ("e-s1",))})
    draw = tree.draw()
    assert draw is not None
    run = object.__new__(_Run)
    run.root = "snap-seed"
    run.tasks = ("t1",)
    run.val_tasks = ()
    run.metric = "correct"
    run.options = normalize_config({"gap": {"task_episodes": 1}})
    run.tree = tree
    run._checkpoint_dirty = False
    run._stop_reason = None
    run._restored_stop_state = False
    run.state = dict(
        phase="train",
        tree=tree.to_state(),
        work={"attempt-00000001:episode:0:1": ("episode", "attempt-00000001", "t1", 1)},
        attempts={
            "attempt-00000001": dict(
                draw=draw.number, base=SEED, focus=["t1"], ref="e-s1", snapshot="snap-1", optimize_key="opt-1"
            )
        },
        batches={"attempt-00000001": dict(snapshot="snap-1", tasks={"t1": dict(checkpoint=1, pending=1, episodes=[])})},
        placements={},
        committed_decisions=[],
        episodes=0,
        stalled=0,
        admitted_snapshots={"snap-seed": SEED, "snap-1": "attempt-00000001"},
        admitted_hashes={},
        imported_nodes=[],
        imported_evaluations=[],
        held_out={},
        held_out_eval_ids={},
        held_out_done_ordinals={},
        held_out_failures=[],
        held_out_retries={},
        held_out_recovery_round=0,
        digested=[],
        digest_records={},
        digest_queue=[],
        digest_in_flight={},
        digest_retries={},
        digest_seq=0,
        wrapper=dict(prefix=[], suffix=[]),
        stop_reason=None,
        checkpoint_index=0,
        pending_checkpoint_index=None,
        pending_checkpoint_train_only=False,
    )
    # 1. _queue_task must emit accept_completed_on_stop=True.
    run.state["batches"]["attempt-00000001"]["tasks"]["t1"]["pending"] = 0
    run.state["work"] = {}
    queued = run._queue_task("attempt-00000001", "t1", 0)
    assert queued[0].get("accept_completed_on_stop") is True

    # 2. run() recovers an archived complete report if wait_completed() raises BudgetExhausted from a sibling handle.
    archived_report = {
        "evaluation_id": "m:attempt-00000001:episode:0:1",
        "snapshot_id": "snap-1",
        "split": "train",
        "complete": True,
        "conditions": {"metrics": {"correct": {"direction": "maximize"}}},
        "items": [{"task_id": "t1", "status": "graded", "scores": {"correct": 1}}],
    }
    committed: list[str] = []
    stop_records: list[dict[str, Any]] = []
    published: list[int] = []

    def _wait_boom():
        raise BudgetExhausted("budget_exhausted")

    stream = SimpleNamespace(
        index=0,
        pending=("attempt-00000001:episode:0:1",),
        queued=(),
        managed_key=lambda k: f"m:{k}",
        wait_completed=_wait_boom,
        commit=lambda **_kw: setattr(stream, "pending", ()),
        cancel_pending=lambda: setattr(stream, "pending", ()),
    )
    run.search = stream
    run.runtime = SimpleNamespace(
        max_attempts=1,
        stop_reason=lambda: "budget_exhausted",
        config={"run_seed": 0},
        evaluation_report=lambda eid: archived_report if eid == "m:attempt-00000001:episode:0:1" else None,
        load_record=lambda _k: None,
        record=lambda k, v: stop_records.append((k, v)),
        commit_candidate_decision=lambda aid, **_kw: committed.append(aid),
        commit_round=lambda _m, idx, _st, _sn: published.append(idx),
        finish_attempt=lambda *_a, **_kw: None,
        terminal=lambda aid: {"status": "search_decided"} if aid in committed else None,
        artifact=lambda *_a, **_kw: (_ for _ in ()).throw(KeyError("missing")),
        view=lambda sid: SimpleNamespace(snapshot_id=sid, files={}),
        finish_candidate_search=lambda reason, **kw: SimpleNamespace(reason=reason, **kw),
        finish_selected=lambda reason, *_a, **kw: SimpleNamespace(reason=reason, **kw),
    )
    res = run.run()
    assert run.tree.node("attempt-00000001") is not None
    assert run.tree.node("attempt-00000001").evidence["t1"].observed.tally.passes == 1
    assert "attempt-00000001" in committed
    assert published, "Checkpoint for recovered settlement must be published before stop"
    assert res.reason == "budget_exhausted"


@pytest.mark.parametrize("replay_mode", [False, True])
def test_audit3_1b_stop_path_publishes_dirty_checkpoint_before_breaking(replay_mode: bool) -> None:
    """Audit 1b: Both live stop and replay stop must publish a pending/dirty checkpoint before breaking."""
    run = object.__new__(_Run)
    run.root = "snap-seed"
    run.tasks = ("t1",)
    run.val_tasks = ()
    run.metric = "correct"
    run.options = normalize_config({"gap": {"task_episodes": 1}})
    run.tree = SearchTree(("t1",), gap=GapRules(task_episodes=1))
    run._checkpoint_dirty = False
    run._stop_reason = None
    events: list[str] = []
    stop_active = {"v": False}
    bundle = {
        "_wallace_frontier_bundle": 1,
        "state": dict(
            phase="train",
            tree=run.tree.to_state(),
            work={},
            attempts={},
            batches={},
            placements={},
            committed_decisions=[],
            episodes=1,
            stalled=0,
            admitted_snapshots={"snap-seed": SEED},
            admitted_hashes={},
            imported_nodes=[],
            imported_evaluations=[],
            held_out={},
            held_out_eval_ids={},
            held_out_done_ordinals={},
            held_out_failures=[],
            held_out_retries={},
            held_out_recovery_round=0,
            digested=[],
            digest_records={},
            digest_queue=[],
            digest_in_flight={},
            digest_retries={},
            digest_seq=0,
            wrapper=dict(prefix=[], suffix=[]),
            stop_reason="budget_exhausted",
            checkpoint_index=1,
            pending_checkpoint_index=1,
            pending_checkpoint_train_only=False,
        ),
        "successors": [],
        "cancel": [],
        "stop_reason": "budget_exhausted",
        "publish_idx": 1,
    }
    run.state = dict(
        phase="train",
        tree=run.tree.to_state(),
        work={"seed:episode:0:1": ("episode", SEED, "t1", 1)},
        attempts={},
        batches={SEED: dict(snapshot="snap-seed", tasks={"t1": dict(checkpoint=1, pending=1, episodes=[])})},
        placements={},
        committed_decisions=[],
        episodes=0,
        stalled=0,
        admitted_snapshots={"snap-seed": SEED},
        admitted_hashes={},
        imported_nodes=[],
        imported_evaluations=[],
        held_out={},
        held_out_eval_ids={},
        held_out_done_ordinals={},
        held_out_failures=[],
        held_out_retries={},
        held_out_recovery_round=0,
        digested=[],
        digest_records={},
        digest_queue=[],
        digest_in_flight={},
        digest_retries={},
        digest_seq=0,
        wrapper=dict(prefix=[], suffix=[]),
        stop_reason=None,
        checkpoint_index=0,
        pending_checkpoint_index=None,
        pending_checkpoint_train_only=False,
    )
    run.runtime = SimpleNamespace(
        max_attempts=0,
        stop_reason=lambda: "budget_exhausted" if stop_active["v"] else None,
        config={"run_seed": 0},
        commit_round=lambda _m, idx, _st, _sn: events.append(f"publish:{idx}"),
        record=lambda k, _v: events.append(f"record:{k}"),
        load_record=lambda k: bundle if (replay_mode and k == "wallace:frontier:wallace:0") else None,
    )

    def _wait():
        stop_active["v"] = True
        return (
            SimpleNamespace(
                key="seed:episode:0:1",
                failed=False,
                value={
                    "evaluation_id": "m:seed:episode:0:1",
                    "complete": True,
                    "conditions": {"metrics": {"correct": {"direction": "maximize"}}},
                    "items": [{"task_id": "t1", "status": "graded", "scores": {"correct": 0}}],
                },
            ),
        )

    stream = SimpleNamespace(
        index=0,
        pending=("seed:episode:0:1",),
        queued=(),
        managed_key=lambda k: f"m:{k}",
        wait_completed=_wait,
        commit=lambda **_kw: setattr(stream, "pending", ()),
        cancel_pending=lambda: setattr(stream, "pending", ()),
    )
    run.search = stream
    run._run_main_stream()
    assert "publish:1" in events, f"replay_mode={replay_mode}: missing publish:1 in {events}"
    if not replay_mode:
        assert events.index("publish:1") < events.index("record:wallace:stop")


def test_audit3_2_checkpoint_display_excludes_dead_filtered_and_unfinished_snapshots() -> None:
    """Audit 2: dump().snapshots keeps full archive dependency closure, while display()['population']
    contains ONLY live placed nodes (never dead, filter-rejected, or unfinished snapshots)."""
    tree = SearchTree(("t1",), gap=GapRules(task_episodes=1), placement=PlacementRules(require_gain=True))
    tree.plant_seed("snap-seed", {"t1": Observation(Tally(1, 0), ("e-s1",))})
    d_live = tree.draw()
    assert d_live is not None
    tree.place(d_live.number, "attempt-00000001", "snap-live", {"t1": Observation(Tally(1, 1), ("e-1",))})
    d_dead = tree.draw()
    assert d_dead is not None
    dead_out = tree.place(d_dead.number, "attempt-00000002", "snap-dead", {"t1": Observation(Tally(1, 0), ("e-2",))})
    assert dead_out.node.dead is True

    state = {
        "tree": tree.to_state(),
        "admitted_snapshots": {
            "snap-seed": SEED,
            "snap-live": "attempt-00000001",
            "snap-dead": "attempt-00000002",
            "snap-measuring": "attempt-00000004",
        },
        "attempts": {
            "attempt-00000003": {"snapshot": "snap-filtered-out"},
            "attempt-00000004": {"snapshot": "snap-measuring"},
        },
        "batches": {
            "attempt-00000004": {"snapshot": "snap-measuring", "tasks": {}},
        },
    }
    cp = WallaceCheckpoint()
    dumped = cp.dump(state)
    assert set(dumped.snapshots) >= {"snap-seed", "snap-live", "snap-dead", "snap-filtered-out", "snap-measuring"}
    shown = cp.display(state)
    assert shown["population"] == ["snap-seed", "snap-live"]
    assert shown["current_version"] == "snap-seed"
    empty_shown = cp.display({})
    assert empty_shown == {"population": [], "current_version": None}


def test_audit3_3_select_budget_exhaustion_finishes_attempt_before_stop_and_finish_closes_orphans() -> None:
    """Audit 3: _refill() must call finish_attempt BEFORE persisting wallace:stop,
    and _finish() must close unterminated local placements / archive attempts."""
    from corsi.substrate.metering.llm_meter import BudgetExhausted

    tree = SearchTree(("t1",), gap=GapRules(task_episodes=1))
    tree.plant_seed("snap-seed", {"t1": Observation(Tally(1, 0), ("e-s1",))})
    order: list[str] = []

    def _exploding_select(*_a, **_kw):
        raise BudgetExhausted("budget_exhausted")

    run = object.__new__(_Run)
    run.root = "snap-seed"
    run.tasks = ("t1",)
    run.val_tasks = ()
    run.metric = "correct"
    run.options = normalize_config({"gap": {"task_episodes": 1}, "proposal_concurrency": 1})
    run.tree = tree
    run._stop_reason = None
    run._checkpoint_dirty = False
    run.state = dict(
        phase="train",
        tree=tree.to_state(),
        work={},
        attempts={},
        batches={},
        placements={},
        committed_decisions=[],
        episodes=1,
        stalled=0,
        admitted_snapshots={"snap-seed": SEED},
        admitted_hashes={},
        imported_nodes=[],
        imported_evaluations=[],
        held_out={},
        held_out_eval_ids={},
        held_out_done_ordinals={},
        held_out_failures=[],
        held_out_retries={},
        held_out_recovery_round=0,
        digested=[],
        digest_records={},
        digest_queue=[],
        digest_in_flight={},
        digest_retries={},
        digest_seq=0,
        wrapper=dict(prefix=[], suffix=[]),
    )
    run.runtime = SimpleNamespace(
        max_attempts=5,
        stop_reason=lambda: None,
        config={"run_seed": 0},
        operators={"select": object()},
        resolve_operators=lambda: {"select": object()},
        compute=lambda *_a, **_kw: _exploding_select(),
        start=lambda aid, **_kw: order.append(f"start:{aid}"),
        finish_attempt=lambda aid, status, *_a, **_kw: order.append(f"finish:{aid}:{status}"),
        record=lambda k, _v: order.append(f"record:{k}"),
        terminal=lambda _aid: None,
    )
    with pytest.raises(BudgetExhausted):
        run._refill()
    assert order.index("finish:attempt-00000001:failed") < order.index("record:wallace:select-stop")
    assert "record:wallace:stop" not in order

    # Also verify _finish() closes an unterminated local placement AND an archive attempt_started
    # orphan using the real Archive.query() shape (row["event"]["attempt_id"]).
    finished_orphans: list[tuple[str, str]] = []
    run._stop_reason = "budget_exhausted"
    run.state["placements"] = {"attempt-00000001": {"rejected": True, "reason": "budget_exhausted"}}
    run.runtime.stop_reason = lambda: "budget_exhausted"
    run.runtime.finish_attempt = lambda aid, status, *_a, **_kw: finished_orphans.append((aid, status))
    run.runtime.finish_selected = lambda reason, *_a, **_kw: SimpleNamespace(reason=reason)
    run.runtime.load_record = lambda _k: None
    run.runtime.record = lambda *_a, **_kw: None
    run.runtime._kernel = SimpleNamespace(
        archive=SimpleNamespace(
            query=lambda *, kind: [{"event": {"attempt_id": "orphan-archive-1"}}] if kind == "attempt_started" else []
        )
    )
    run._finish()
    assert ("attempt-00000001", "failed") in finished_orphans
    assert ("orphan-archive-1", "failed") in finished_orphans


def test_audit3_4_publish_checkpoint_carries_proposer_evidence_and_drops_from_live_state() -> None:
    """Audit 4: _publish_checkpoint exports placed nodes' wallace-notes and wallace-edits under
    checkpoint_state['evidence'] matching lifecycle._checkpoint_artifact, and _rebuild_imported_work drops it."""
    tree = SearchTree(("t1",), gap=GapRules(task_episodes=1))
    tree.plant_seed("snap-seed", {"t1": Observation(Tally(1, 0), ("e-s1",))})
    d = tree.draw()
    assert d is not None
    tree.place(d.number, "attempt-00000001", "snap-1", {"t1": Observation(Tally(1, 1), ("e-1",))})
    notes = {"hypothesis": "Add concise rule", "explanation": "Fixed ambiguity"}
    edits = [{"surface": "prompt_section", "name": "rule", "kind": "add", "target_tasks": ["t1"]}]
    digests = {"digests": [{"node_id": "attempt-00000001", "task_id": "t1", "passed_episode": "e-1", "digest": "ok"}]}
    published: list[dict[str, Any]] = []
    run = object.__new__(_Run)
    run.root = "snap-seed"
    run.tasks = ("t1",)
    run.val_tasks = ()
    run.metric = "correct"
    run.options = normalize_config({"gap": {"task_episodes": 1}})
    run.tree = tree
    run.state = dict(
        phase="train",
        tree=tree.to_state(),
        work={},
        attempts={"attempt-00000001": {"draw": d.number, "optimize_key": "attempt-00000001:optimize"}},
        batches={},
        placements={"attempt-00000001": {"placed_under": SEED, "dead": False, "reason": "gained"}},
        committed_decisions=["attempt-00000001"],
        episodes=1,
        stalled=0,
        admitted_snapshots={"snap-seed": SEED, "snap-1": "attempt-00000001"},
        admitted_hashes={},
        imported_nodes=[],
        imported_evaluations=[],
        digest_records={"d-ok": "digest-call-1", "d-missing": "digest-call-missing"},
        checkpoint_index=0,
        pending_checkpoint_index=None,
        pending_checkpoint_train_only=False,
    )
    run.runtime = SimpleNamespace(
        max_attempts=0,
        stop_reason=lambda: None,
        config={"run_seed": 0},
        artifact=lambda key, name, **_kw: (
            notes
            if (key, name) == ("attempt-00000001:optimize", "wallace-notes")
            else edits
            if (key, name) == ("attempt-00000001:optimize", "wallace-edits")
            else digests
            if (key, name) == ("digest-call-1", "wallace-digests")
            else (_ for _ in ()).throw(KeyError(name))
        ),
        commit_round=lambda _m, _idx, st, _sn: published.append(st),
    )
    run._publish_checkpoint(1)
    assert len(published) == 1
    ev = published[0].get("evidence") or {}
    assert ev["attempt-00000001:optimize/wallace-notes"] == {
        "stage": "optimize",
        "train_feedback": True,
        "value": notes,
    }
    assert ev["attempt-00000001:optimize/wallace-edits"] == {
        "stage": "optimize",
        "train_feedback": True,
        "value": edits,
    }
    assert ev["digest-call-1/wallace-digests"] == {
        "stage": "diagnose",
        "train_feedback": True,
        "value": digests,
    }
    assert "digest-call-missing/wallace-digests" not in ev
    assert "evidence" not in run.state
    run.state["evidence"] = ev
    run._rebuild_imported_work()
    assert "evidence" not in run.state


def test_audit3_5_held_out_rejects_unusable_verdicts_and_cancelled_failure_scores() -> None:
    """Audit 5: complete=True with only ungraded error or cancelled failure-scored items must not
    record False, must not mark ordinal done, and selection_status cannot be 'completed' with 0 measured."""
    tree = SearchTree(("t1",), gap=GapRules(task_episodes=1))
    tree.plant_seed("snap-seed", {"t1": Observation(Tally(1, 0), ("e-s1",))})
    run = object.__new__(_Run)
    run.root = "snap-seed"
    run.tasks = ("t1",)
    run.val_tasks = ("v1",)
    run.metric = "correct"
    run.options = normalize_config({"gap": {"task_episodes": 1}, "held_out_episodes": 1})
    run.tree = tree
    run._stop_reason = None
    records: dict[str, Any] = {}
    run.state = dict(
        phase="held_out",
        tree=tree.to_state(),
        work={},
        attempts={},
        batches={},
        placements={},
        committed_decisions=[],
        imported_nodes=[],
        imported_evaluations=[],
        held_out={},
        held_out_eval_ids={},
        held_out_done_ordinals={},
        held_out_failures=[],
        held_out_retries={},
        held_out_recovery_round=0,
    )
    run.runtime = SimpleNamespace(
        stop_reason=lambda: None,
        record=lambda k, v: records.__setitem__(k, v),
        load_record=lambda k: records.get(k),
        finish_selected=lambda reason, *_a, **kw: SimpleNamespace(reason=reason, **kw),
        terminal=lambda _a: None,
    )
    bad_report = {
        "evaluation_id": "val-bad-1",
        "complete": True,
        "conditions": {"metrics": {"correct": {"direction": "maximize"}}, "require_all_attempted": False},
        "items": [
            {"task_id": "v1", "status": "cancelled", "score_source": "failure", "scores": {"correct": 0}},
        ],
    }
    res = SimpleNamespace(key="held-out:seed:1", failed=False, value=bad_report)
    retry = run._held_out_done(res, SEED, ordinal=1)
    assert len(retry) == 1
    assert run.state["held_out_eval_ids"] == {}
    assert run.state["held_out_done_ordinals"] == {}

    # Second unusable report exhausts retry and goes to held_out_failures with no_usable_verdicts.
    retry2 = run._held_out_done(res, SEED, ordinal=1)
    assert retry2 == []
    assert run.state["held_out_failures"][0]["reason"] == "no_usable_verdicts"

    # Even if held_out_eval_ids somehow has an entry with 0 measured verdicts, selection_status != 'completed'.
    run.state["held_out_failures"] = []
    run.state["held_out_eval_ids"] = {SEED: ["val-empty"]}
    run.state["held_out"] = {SEED: {"v1": [None]}}
    run._finish()
    assert records["wallace:selection"]["status"] == "incomplete_held_out"

    # Real scored task execution failure (require_all_attempted=True, status='error') still records False.
    scored_fail_report = {
        "evaluation_id": "val-scored-fail",
        "complete": True,
        "conditions": {
            "metrics": {"correct": {"direction": "maximize"}},
            "require_all_attempted": True,
        },
        "items": [
            {"task_id": "v1", "status": "error", "score_source": "failure", "scores": {"correct": 0}},
        ],
    }
    run.state["held_out_eval_ids"] = {}
    run.state["held_out_done_ordinals"] = {}
    run.state["held_out"] = {}
    run._held_out_done(SimpleNamespace(key="held-out:seed:1", failed=False, value=scored_fail_report), SEED, ordinal=1)
    assert run.state["held_out"][SEED]["v1"] == [False]
    assert run.state["held_out_eval_ids"][SEED] == ["val-scored-fail"]


def test_audit3_6_local_winner_publishes_val_evidence_in_selected_search() -> None:
    """Audit 6: Local winner determined by held-out Val must pass its Val evaluation_id and
    selected_evaluation to finish_candidate_search (and lifecycle.py must accept verified Val evidence)."""
    tree = SearchTree(("t1",), gap=GapRules(task_episodes=1))
    tree.plant_seed("snap-seed", {"t1": Observation(Tally(1, 0), ("e-s1",))})
    d = tree.draw()
    assert d is not None
    tree.place(d.number, "attempt-00000001", "snap-1", {"t1": Observation(Tally(1, 1), ("e-train-1",))})
    captured: dict[str, Any] = {}
    run = object.__new__(_Run)
    run.root = "snap-seed"
    run.tasks = ("t1",)
    run.val_tasks = ("v1",)
    run.metric = "correct"
    run.options = normalize_config({"gap": {"task_episodes": 1}, "held_out_episodes": 1})
    run.tree = tree
    run._stop_reason = None
    run.state = dict(
        phase="held_out",
        tree=tree.to_state(),
        work={},
        attempts={"attempt-00000001": {"draw": d.number}},
        batches={},
        placements={"attempt-00000001": {"placed_under": SEED, "dead": False, "reason": "gained"}},
        committed_decisions=["attempt-00000001"],
        imported_nodes=[],
        imported_evaluations=[],
        held_out={SEED: {"v1": [False]}, "attempt-00000001": {"v1": [True]}},
        held_out_eval_ids={SEED: ["val-seed-1"], "attempt-00000001": ["val-win-1"]},
        held_out_done_ordinals={SEED: [1], "attempt-00000001": [1]},
        held_out_failures=[],
    )
    run.runtime = SimpleNamespace(
        stop_reason=lambda: None,
        record=lambda *_a, **_kw: None,
        load_record=lambda _k: None,
        terminal=lambda aid: {"status": "search_decided"} if aid == "attempt-00000001" else None,
        finish_candidate_search=lambda reason, **kw: captured.update(reason=reason, **kw) or captured,
    )
    run._finish()
    assert captured["selected_attempt"] == "attempt-00000001"
    assert captured["evaluation_id"] == "val-win-1"
    assert captured["selected_evaluation"] == "val-win-1"


def test_audit3_parity_verdict_triage_inconclusive_and_dead_node_policy() -> None:
    """Parity 1a, 1b, 1c, 2a, 2b, 2c against agent-core 9fae32b56."""
    from corsi.algorithm.wallace.measurement import triage_checkpoints

    # 1a: unequal-count verdict must NOT clamp threshold_count to >= 1.0.
    r4 = GapRules(task_episodes=4, strictness=0.8)
    assert r4.verdict(Tally(4, 2), Tally(1, 1)) == "gained"

    # 1b: triage_checkpoints tests unrounded share before ceiling.
    assert triage_checkpoints(GapRules(task_episodes=5, first_checkpoint=0.30)) == (3, 5)

    # 1c: triage_tolerance > 1.0 is allowed (any finite >= 0).
    assert GapRules(task_episodes=10, triage_tolerance=1.5).triage_tolerance == 1.5

    # 2a: wholly unmeasured task counts as 0/task_episodes -> loses to parent-solved task!
    assert r4.verdict(Tally(4, 2), Tally(0, 0)) == "lost"
    assert r4.verdict(Tally(4, 4), Tally(0, 0)) == "lost"

    # 2b: wholly unmeasured task stays in failed_tasks / focus pool (can_gain == True).
    assert r4.can_gain(Tally(0, 0)) is True

    # 2c: completely inconclusive candidate must be rejected BEFORE tree.place() (no dead node, no WRS penalty).
    tree = SearchTree(("t1",), gap=GapRules(task_episodes=1), sampling=SamplingRules(failed_limit=2.0))
    tree.plant_seed("snap-seed", {"t1": Observation(Tally(1, 0), ("e-s1",))})
    draw = tree.draw()
    assert draw is not None
    finished: list[tuple[Any, Any]] = []
    run = object.__new__(_Run)
    run.root = "snap-seed"
    run.tasks = ("t1",)
    run.val_tasks = ()
    run.metric = "correct"
    run.options = normalize_config({"gap": {"task_episodes": 1}})
    run.tree = tree
    run._checkpoint_dirty = False
    run.state = dict(
        phase="train",
        tree=tree.to_state(),
        work={},
        attempts={"attempt-00000001": dict(draw=draw.number, base=SEED, focus=["t1"], snapshot="snap-inc")},
        batches={
            "attempt-00000001": dict(
                snapshot="snap-inc", tasks={"t1": dict(checkpoint=1, pending=0, episodes=[(1, None, None)])}
            )
        },
        placements={},
        committed_decisions=[],
        stalled=0,
    )
    run.runtime = SimpleNamespace(
        finish_attempt=lambda *a, **kw: finished.append((a, kw)),
        commit_candidate_decision=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not commit")),
        record=lambda *_a, **_kw: None,
    )
    run._settle("attempt-00000001")
    assert tree.node("attempt-00000001") is None
    standings, _, _ = tree.standings()
    assert standings[0].failed_draws == 0
    assert finished[0][0][:3] == ("attempt-00000001", "failed", "no_measured_episodes")


def test_audit3_integration_recipe_named_models_seed_and_mixed_keys(recipe_config, tmp_path) -> None:
    """Integration 2, 4, 5: reject external-agent clients under worker.models at recipe validation time,
    shipped recipes inherit loop.run_seed, and mixed str/int worker.models keys raise ValueError/RecipeError."""
    from pathlib import Path

    import yaml

    from corsi.application.harness import _worker_named_models
    from corsi.kernel.recipe import RecipeError, normalize_recipe

    # Integration 4: shipped YAMLs must not hardcode random_seed: 0.
    repo_root = Path(__file__).resolve().parents[4]
    wallace_recipe_doc = yaml.safe_load((repo_root / "corsi/algorithm/wallace/recipe.yaml").read_text(encoding="utf-8"))
    assert wallace_recipe_doc["orchestrator"]["operators"]["optimize"]["config"].get("random_seed") is None
    searchqa_doc = yaml.safe_load(
        (repo_root / "examples/searchqa/variants/liteagent-searchqa-wallace.yaml").read_text(encoding="utf-8")
    )
    assert searchqa_doc["orchestrator"]["operators"]["optimize"]["config"].get("random_seed") is None

    # Integration 5: mixed str/int keys raise ValueError / RecipeError (not TypeError).
    with pytest.raises(ValueError, match="lowercase"):
        _worker_named_models({"models": {"research": {"model_env": "M"}, 1: {"model_env": "X"}}})

    (tmp_path / "source").mkdir()
    base_recipe = {
        "name": "mixed-keys-test",
        "target": {
            "source": "source",
            "include": ["**"],
            "exclude": [],
            "adapter": {"module": "corsi.adapters.target.local", "name": "LocalTarget", "config": {}},
        },
        "scope": {"editable": ["prompts/**"], "readonly": [], "no_access": []},
        "loop": {"max_attempts": 1, "stage_timeout": 60, "max_retries": 0},
        "evaluation": {
            "repetitions": 1,
            "benchmark": {"module": "corsi.adapters.benchmark.searchqa", "name": "SearchQABenchmark", "config": {}},
        },
        "orchestrator": {
            "use": "wallace",
            "config": {},
            "operators": {
                "select": {"use": "wallace_wrs_selector", "config": {}},
                "diagnose": {"use": "wallace_digester", "config": {}},
                "optimize": {"use": "wallace_agent_proposer", "config": {}},
                "filter": {"use": "wallace_package_guard", "config": {}},
            },
        },
        "worker": {
            "provider": "openai-compatible",
            "model_name": "main-m",
            "client": {"module": "corsi.substrate.metering.model_client", "name": "AgentCoreClient", "config": {}},
            "models": {
                "research": {
                    "provider": "openai-compatible",
                    "model_name": "res-m",
                    "client": {
                        "module": "corsi.substrate.metering.model_client",
                        "name": "AgentCoreClient",
                        "config": {},
                    },
                },
                1: {
                    "provider": "openai-compatible",
                    "model_name": "bad-m",
                    "client": {
                        "module": "corsi.substrate.metering.model_client",
                        "name": "AgentCoreClient",
                        "config": {},
                    },
                },
            },
        },
    }
    # Verify invalid string key hits worker.models path in normalize_recipe(), and mixed int/str keys
    # raise RecipeError ("JSON keys must be strings") in normalize_recipe() and ValueError in _worker_named_models().
    bad_str_recipe = copy.deepcopy(base_recipe)
    bad_str_recipe["worker"]["models"] = {
        "BadKey": {
            "provider": "openai-compatible",
            "model_name": "bad-m",
            "client": {"module": "corsi.substrate.metering.model_client", "name": "AgentCoreClient", "config": {}},
        }
    }
    with pytest.raises(RecipeError) as bad_str_exc:
        normalize_recipe(bad_str_recipe, components=False, base_dir=tmp_path)
    assert any(err["path"] == "worker.models" for err in bad_str_exc.value.errors), bad_str_exc.value.errors
    with pytest.raises(RecipeError) as mixed_exc:
        normalize_recipe(base_recipe, components=False, base_dir=tmp_path)
    assert any("JSON keys must be strings" in err["reason"] for err in mixed_exc.value.errors)

    # Integration 2: Workspace Recipe rejects AgentClient (corsi.external-agent.v1) under worker.models.
    ext_recipe = copy.deepcopy(recipe_config)
    ext_recipe["worker"] = {
        "provider": "openai-compatible",
        "model_name": "environment-selected-agent",
        "client": {
            "module": "corsi.substrate.metering.model_client",
            "name": "AgentCoreClient",
            "config": {
                "client_provider": "OpenAI",
                "api_key_env": "OPENAI_API_KEY",
                "api_base_env": "OPENAI_BASE_URL",
                "model_env": "MODEL_NAME",
            },
        },
        "models": {
            "research": {
                "provider": "openai-compatible",
                "model_name": "environment-selected-agent",
                "client": {
                    "module": "corsi.adapters.worker.client",
                    "name": "AgentClient",
                    "config": {
                        "backend": "liteagent",
                        "api_key_env": "OPENAI_API_KEY",
                        "base_url_env": "OPENAI_BASE_URL",
                        "model_env": "WORKER_MODEL_NAME",
                        "max_turns": 1,
                        "timeout": 60,
                        "operations": ["ask"],
                    },
                },
            }
        },
    }
    with pytest.raises(RecipeError) as ext_exc:
        normalize_recipe(ext_recipe, components=True, base_dir=tmp_path)
    assert any("worker.models.research.client" in err["path"] for err in ext_exc.value.errors), ext_exc.value.errors


def test_critic1_verdict_low_strictness_antisymmetry_and_direct_boundaries() -> None:
    """Round-1 Critic 2: low-strictness verdict antisymmetry, overflow guard, Tally/selection/sampling/tree bounds."""
    import math

    from corsi.algorithm.wallace.sampling import SamplingRules
    from corsi.algorithm.wallace.selection import finalists, rank_finalists

    low_gap = GapRules(task_episodes=4, strictness=0.1)
    assert low_gap.verdict(Tally(1, 1), Tally(5, 4)) == "lost"
    assert low_gap.verdict(Tally(5, 4), Tally(1, 1)) == "gained"
    assert GapRules(task_episodes=2, strictness=0.01).passed(Tally(10, 9)) is False
    assert GapRules(task_episodes=4, strictness=1e308).gap_of(4) == 4

    with pytest.raises(ValueError, match="Invalid Wallace RSI episode counts"):
        Tally(True, True, False)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Invalid Wallace RSI episode counts"):
        Tally(4.5, 2.5, 0.0)  # type: ignore[arg-type]

    tree = SearchTree(("t1",), gap=GapRules(task_episodes=1))
    seed = tree.plant_seed("snap-seed", {"t1": Observation(Tally(0, 0), ())})
    d1 = tree.draw()
    assert d1 is not None
    # Inheriting an unmeasured (measured == 0) parent task must NOT discard candidate's own observation.
    placed = tree.place(
        d1.number,
        "attempt-00000001",
        "snap-1",
        {"t1": Observation(Tally(1, 1), ("e-1",))},
        inherited=["t1"],
    )
    assert placed.node.evidence["t1"].effective.tally == Tally(1, 1)
    d2 = tree.draw()
    assert d2 is not None
    assert len(tree.open_draws) == 1
    with pytest.raises(ValueError, match="Duplicate Wallace node_id"):
        tree.place(d2.number, "attempt-00000001", "snap-dup", {"t1": Observation(Tally(1, 0), ("e-2",))})
    assert len(tree.open_draws) == 1

    with pytest.raises(ValueError, match="nonnegative"):
        finalists(seed, tree.live_nodes, -1)
    dedup_rank = rank_finalists(seed, [seed, placed.node, placed.node], {})
    assert [row.node_id for row in dedup_rank] == [SEED, "attempt-00000001"]
    with pytest.raises(ValueError, match="training_weight"):
        rank_finalists(seed, [placed.node], {}, training_weight=float("nan"))

    rules = SamplingRules()
    with pytest.raises(ValueError, match="nonnegative"):
        rules.child_penalty(-0.5)
    overflow_rules = SamplingRules(failed_limit=1e-300, failed_power=4.0)
    assert math.isinf(overflow_rules.failed_penalty(2))


@pytest.mark.parametrize("status", ["cancelled", "not_started", "error"])
def test_critic1_unsettled_failure_items_ignored_everywhere(status: str) -> None:
    """Round-1 Critics 1 & 2: default require_all_attempted=False treats non-graded failure-scored items
    as inconclusive across _verdict(), _item_passed(), and clean_corsi_episode()."""
    from corsi.algorithm.wallace.digester.trace_adapter import clean_corsi_episode

    conditions = {
        "metrics": {"correct": {"direction": "maximize"}},
        "require_all_graded": False,
        "require_all_attempted": False,
    }
    item = {"task_id": "t1", "status": status, "score_source": "failure", "scores": {"correct": 0}}
    run = object.__new__(_Run)
    run.metric = "correct"
    run.search = SimpleNamespace(managed_key=lambda key: f"m:{key}")
    res = SimpleNamespace(
        key="attempt-1:episode:0:1",
        value={"evaluation_id": "m:attempt-1:episode:0:1", "complete": True, "conditions": conditions, "items": [item]},
    )
    assert run._verdict(res, "t1") == (None, None)
    assert run._item_passed(item, conditions) is None
    cleaned = clean_corsi_episode(task_id="t1", item=item, primary_metric="correct", conditions=conditions)
    assert cleaned.outcome.resolved is None


def test_critic1_held_out_requires_metric_direction_and_rejects_duplicate_tasks() -> None:
    """Round-1 Critic 2: _held_out_done rejects missing metric direction and duplicate task_id."""
    from corsi.contracts.validation import InvalidEvaluationResult

    tree = SearchTree(("t1",), gap=GapRules(task_episodes=1))
    tree.plant_seed("snap-seed", {"t1": Observation(Tally(1, 0), ("e-s1",))})
    run = object.__new__(_Run)
    run.metric = "correct"
    run.val_tasks = ("v1",)
    run.tree = tree
    run.options = normalize_config({"gap": {"task_episodes": 1}, "held_out_episodes": 1})
    run.state = {"work": {}, "held_out": {}, "held_out_eval_ids": {}, "held_out_done_ordinals": {}}
    run.runtime = SimpleNamespace(stop_reason=lambda: None)

    missing_dir = SimpleNamespace(
        key="held-out:seed:1",
        failed=False,
        value={"evaluation_id": "v-1", "complete": True, "conditions": {}, "items": []},
    )
    with pytest.raises(InvalidEvaluationResult, match="maximized"):
        run._held_out_done(missing_dir, SEED, 1)

    dup_items = SimpleNamespace(
        key="held-out:seed:1",
        failed=False,
        value={
            "evaluation_id": "v-2",
            "complete": True,
            "conditions": {"metrics": {"correct": {"direction": "maximize"}}},
            "items": [
                {"task_id": "v1", "status": "graded", "scores": {"correct": 1}},
                {"task_id": "v1", "status": "graded", "scores": {"correct": 0}},
            ],
        },
    )
    with pytest.raises(InvalidEvaluationResult, match="duplicated task"):
        run._held_out_done(dup_items, SEED, 1)


def test_critic1_pending_checkpoint_stop_paths_and_refill_stop_deferral() -> None:
    """Round-1 Critic 1: pending_checkpoint_index flushes on restored-stop resume and frontier replay,
    and _refill() defers write-once wallace:stop until run() recovers archive and flushes checkpoint."""
    from corsi.substrate.metering.llm_meter import BudgetExhausted

    def _base_run(tree: SearchTree) -> _Run:
        r = object.__new__(_Run)
        r.root = "snap-seed"
        r.tasks = ("t1",)
        r.val_tasks = ()
        r.metric = "correct"
        r.options = normalize_config({"gap": {"task_episodes": 1}, "proposal_concurrency": 1})
        r.tree = tree
        r._stop_reason = None
        r._restored_stop_state = False
        r._checkpoint_dirty = False
        r.state = dict(
            phase="train",
            tree=tree.to_state(),
            work={},
            attempts={},
            batches={},
            placements={},
            committed_decisions=[],
            episodes=1,
            stalled=0,
            admitted_snapshots={"snap-seed": SEED},
            admitted_hashes={},
            imported_nodes=[],
            imported_evaluations=[],
            held_out={},
            held_out_eval_ids={},
            held_out_done_ordinals={},
            held_out_failures=[],
            held_out_retries={},
            held_out_recovery_round=0,
            digested=[],
            digest_records={},
            digest_queue=[],
            digest_in_flight={},
            digest_retries={},
            digest_seq=0,
            checkpoint_index=1,
            pending_checkpoint_index=2,
            pending_checkpoint_train_only=False,
            wrapper=dict(prefix=[], suffix=[]),
        )
        return r

    # Path A/C: restored _stop_reason skips _run_main_stream() but MUST still flush pending_checkpoint_index=2.
    tree_a = SearchTree(("t1",), gap=GapRules(task_episodes=1))
    tree_a.plant_seed("snap-seed", {"t1": Observation(Tally(1, 0), ("e-s1",))})
    run_a = _base_run(tree_a)
    run_a._stop_reason = "budget_exhausted"
    published_a: list[int] = []
    run_a.search = SimpleNamespace(pending=[], queued=[], index=0, cancel=lambda _k: None, drain_cancelled=lambda: None)
    run_a.runtime = SimpleNamespace(
        stop_reason=lambda: "budget_exhausted",
        load_record=lambda _k: None,
        record=lambda *_a, **_kw: None,
        terminal=lambda _a: None,
        commit_round=lambda _m, idx, *_a: published_a.append(idx),
        finish_selected=lambda reason, *_a, **_kw: SimpleNamespace(reason=reason),
    )
    run_a.run()
    assert published_a == [2]
    assert run_a.state["pending_checkpoint_index"] is None

    # Refill deferral: BudgetExhausted inside _refill() finishes attempt, flushes checkpoint, THEN writes wallace:stop.
    tree_r = SearchTree(("t1",), gap=GapRules(task_episodes=1))
    tree_r.plant_seed("snap-seed", {"t1": Observation(Tally(1, 0), ("e-s1",))})
    run_r = _base_run(tree_r)
    run_r.state["pending_checkpoint_index"] = None
    run_r._checkpoint_dirty = True
    events: list[str] = []

    class _Stream:
        pending = ["k1"]
        queued: list[str] = []
        index = 0

        def wait_completed(self):
            raise BudgetExhausted("budget_exhausted")

        def managed_key(self, key: str) -> str:
            return f"m:{key}"

        def cancel(self, _key: str) -> None:
            pass

        def drain_cancelled(self) -> None:
            pass

    def _rec(k: str, _v: Any) -> None:
        events.append(f"record:{k}")

    stop_state: dict[str, str | None] = {"reason": None}

    def _select_exhausted(*_a, **_kw):
        stop_state["reason"] = "budget_exhausted"
        raise BudgetExhausted("budget_exhausted")

    run_r.search = _Stream()
    run_r.runtime = SimpleNamespace(
        max_attempts=5,
        stop_reason=lambda: stop_state["reason"],
        config={"run_seed": 0},
        operators={"select": object()},
        resolve_operators=lambda: {"select": object()},
        compute=_select_exhausted,
        start=lambda aid, **_kw: events.append(f"start:{aid}"),
        finish_attempt=lambda aid, status, *_a, **_kw: events.append(f"finish:{aid}:{status}"),
        record=_rec,
        load_record=lambda _k: None,
        terminal=lambda _a: None,
        commit_round=lambda _m, idx, *_a: events.append(f"checkpoint:{idx}"),
        finish_selected=lambda reason, *_a, **_kw: SimpleNamespace(reason=reason),
    )
    # First exercise _refill() directly: must flush checkpoint, write wallace:select-stop, and defer wallace:stop.
    with pytest.raises(BudgetExhausted):
        run_r._refill()
    assert events.index("finish:attempt-00000001:failed") < events.index("checkpoint:2")
    assert events.index("checkpoint:2") < events.index("record:wallace:select-stop")
    assert "record:wallace:stop" not in events
    # Now exercise run() resuming after wallace:select-stop: finalizes wallace:stop without wait_completed().
    run_r.run()
    assert "record:wallace:stop" in events

    # Fresh run_r2 hitting BudgetExhausted inside wait_completed(): checkpoint flushes strictly BEFORE wallace:stop.
    run_r2 = _base_run(tree_r)
    run_r2.state["pending_checkpoint_index"] = None
    run_r2._checkpoint_dirty = True
    events2: list[str] = []
    run_r2.search = _Stream()
    run_r2.runtime = SimpleNamespace(
        max_attempts=5,
        stop_reason=lambda: "budget_exhausted",
        record=lambda k, _v: events2.append(f"record:{k}"),
        load_record=lambda _k: None,
        terminal=lambda _a: None,
        commit_round=lambda _m, idx, *_a: events2.append(f"checkpoint:{idx}"),
        finish_selected=lambda reason, *_a, **_kw: SimpleNamespace(reason=reason),
    )
    run_r2.run()
    assert events2.index("checkpoint:2") < events2.index("record:wallace:stop")


def test_critic1_finish_skips_placed_uncommitted_and_recovery_and_inflight_requeue() -> None:
    """Round-1 Critic 1: _finish() loop 3 must not overwrite placed uncommitted attempts with failed,
    _recover_archived_on_stop passes recovery_round with allow_retry=False, and _rebuild_imported_work
    re-queues digest_in_flight entries."""
    tree = SearchTree(("t1",), gap=GapRules(task_episodes=1))
    tree.plant_seed("snap-seed", {"t1": Observation(Tally(1, 0), ("e-s1",))})
    d = tree.draw()
    assert d is not None
    tree.place(d.number, "attempt-00000001", "snap-1", {"t1": Observation(Tally(1, 1), ("e-1",))})
    finished: list[str] = []
    committed: list[str] = []
    run = object.__new__(_Run)
    run.root = "snap-seed"
    run.tasks = ("t1",)
    run.val_tasks = ("v1",)
    run.metric = "correct"
    run.options = normalize_config({"gap": {"task_episodes": 1}, "held_out_episodes": 1})
    run.tree = tree
    run._stop_reason = None
    run._checkpoint_dirty = False
    run.state = dict(
        phase="held_out",
        tree=tree.to_state(),
        work={"held-out:seed:1:rr2": ("held_out", SEED, None, 1)},
        attempts={"attempt-00000001": {"draw": d.number, "snapshot": "snap-1", "focus": ["t1"], "base": SEED}},
        batches={},
        placements={"attempt-00000001": {"placed_under": SEED, "dead": False, "reason": "gained"}},
        committed_decisions=[],
        imported_nodes=[],
        imported_evaluations=[],
        held_out={},
        held_out_eval_ids={},
        held_out_done_ordinals={},
        held_out_failures=[],
        held_out_retries={},
        held_out_recovery_round=2,
        digested=["done-key"],
        digest_records={},
        digest_queue=[],
        digest_in_flight={
            "b1": [
                {"key": "done-key", "node_id": SEED, "task_id": "t1", "eval_id": "e-s1", "priority": 0},
                {
                    "key": "inflight-key",
                    "node_id": "attempt-00000001",
                    "task_id": "t1",
                    "eval_id": "e-1",
                    "priority": 1,
                },
            ]
        },
    )
    run.runtime = SimpleNamespace(
        stop_reason=lambda: None,
        terminal=lambda _aid: None,
        finish_attempt=lambda aid, *_a, **_kw: finished.append(aid),
        commit_candidate_decision=lambda aid, *_a, **_kw: committed.append(aid),
        evaluation_report=lambda _eid: {
            "evaluation_id": "val-empty",
            "complete": True,
            "conditions": {"metrics": {"correct": {"direction": "maximize"}}, "require_all_attempted": False},
            "items": [{"task_id": "v1", "status": "cancelled", "score_source": "failure", "scores": {"correct": 0}}],
        },
        record=lambda *_a, **_kw: None,
        load_record=lambda _k: None,
        finish_candidate_search=lambda reason, **kw: SimpleNamespace(reason=reason, **kw),
        finish_selected=lambda reason, *_a, **kw: SimpleNamespace(reason=reason, **kw),
        _kernel=SimpleNamespace(
            archive=SimpleNamespace(
                query=lambda *, kind: (
                    [{"event": {"attempt_id": "attempt-00000001"}}] if kind == "attempt_started" else []
                )
            )
        ),
    )
    stream = SimpleNamespace(managed_key=lambda k: f"m:{k}")
    run._recover_archived_on_stop(stream, recovery_round=2)
    assert run.state["work"] == {}
    assert run.state["held_out_failures"] == [
        {"key": "held-out:seed:1:rr2", "node_id": SEED, "ordinal": 1, "reason": "no_usable_verdicts"}
    ]
    run._stop_reason = "budget_exhausted"
    run._finish()
    assert finished == []
    assert committed == ["attempt-00000001"]

    run._rebuild_imported_work()
    assert run.state["digest_in_flight"] == {}
    assert [entry["key"] for entry in run.state["digest_queue"]] == ["inflight-key"]


def test_critic1_utf8_checkpoint_evidence_and_digester_redaction() -> None:
    """Round-1 Critics 1 & 3: UTF-8 CJK checkpoint evidence uses UTF-8 byte length (not ASCII-escaped),
    and WallaceDigester redacts secrets in failed episode error strings."""
    import json

    from corsi.algorithm.wallace.operators.diagnose.wallace_digester import WallaceDigester
    from corsi.algorithm.wallace.proposer.model_bridge import error_message
    from corsi.orchestration.runtime import OrchestrationRuntime

    # 40 KB of UTF-8 CJK fits inside NOTES_MAX_BYTES=65536 even though ensure_ascii=True expands it past 80 KB.
    cjk_text = "中" * 14000
    payload = {"hypothesis": cjk_text, "explanation": ""}
    assert len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) <= 65536
    assert len(json.dumps(payload, ensure_ascii=True).encode("utf-8")) > 65536
    fake_runtime = object.__new__(OrchestrationRuntime)
    fake_runtime._kernel = SimpleNamespace(
        journal=SimpleNamespace(
            get=lambda k: (
                {"state": {"evidence": {"opt-1/wallace-notes": {"value": payload}}}} if k == "branch:state" else None
            )
        )
    )
    resolved = fake_runtime.artifact("opt-1", "wallace-notes", max_bytes=65536)
    assert resolved["hypothesis"] == cjk_text

    # Secret redaction in WallaceDigester failure path.
    secret = "sk-secretkeyvalue1234567890"
    assert secret not in error_message(RuntimeError(f"boom {secret}"))
    recorded: dict[str, Any] = {}

    class _BoomLLM:
        def invoke(self, *_a, **_kw):
            raise RuntimeError(f"auth failed Authorization: Bearer {secret} api_key={secret}")

        async def ainvoke(self, *_a, **_kw):
            raise RuntimeError(f"auth failed Authorization: Bearer {secret} api_key={secret}")

    digester = WallaceDigester(digester_concurrency=1)
    req = SimpleNamespace(
        parent=SimpleNamespace(snapshot_id="snap-seed"),
        rollout=None,
        stage_notes={
            "wallace_primary_metric": "correct",
            "wallace_digest_batch": [
                {
                    "node_id": SEED,
                    "task_id": "t1",
                    "passed_episode": "",
                    "item": {
                        "task_id": "t1",
                        "status": "graded",
                        "scores": {"correct": 0},
                        "calls": [
                            {
                                "stage": "execute",
                                "result": {
                                    "output": {
                                        "task_prompt": "Solve task t1",
                                        "answer": "wrong",
                                        "messages": [
                                            {"role": "assistant", "content": "Checking"},
                                            {
                                                "role": "tool",
                                                "name": "search",
                                                "content": "\n".join(f"tool output line {i}" for i in range(1, 20)),
                                            },
                                            {"role": "assistant", "content": "wrong final answer"},
                                        ],
                                    }
                                },
                            }
                        ],
                    },
                }
            ],
        },
    )
    ctx = SimpleNamespace(
        llm=_BoomLLM(),
        models={},
        record=lambda k, v: recorded.__setitem__(k, v),
        config={},
    )
    report = digester.run(req, ctx)
    plan = json.loads(report.plan)
    assert len(plan["failed"]) == 1
    assert secret not in plan["failed"][0]["error"]
    assert "[redacted]" in plan["failed"][0]["error"]


def test_critic1_jiuwenswarm_wallace_execution_backend_and_model_env_default(tmp_path) -> None:
    """Round-1 Critic 3: jiuwenswarm + Wallace resolves execution='process', _agent_core_client_config
    defaults model_env to WORKER_MODEL_NAME, and _validate_roles accepts worker.backend/operations."""
    from corsi.application.experiment import _validate_roles
    from corsi.application.harness import _agent_core_client_config, harness, worker_configuration, worker_selection

    ops = {"optimize": {"use": "wallace_agent_proposer", "config": {}}}
    sel = worker_selection({"backend": "jiuwenswarm"}, ops, worker={})
    assert sel["execution"] == "process"
    worker_meta, client_cfg = worker_configuration("jiuwenswarm", {}, sel, operators=ops)
    assert worker_meta["client"] == "corsi.substrate.metering.model_client:AgentCoreClient"
    assert client_cfg["model_env"] == "WORKER_MODEL_NAME"

    assert _agent_core_client_config({})["model_env"] == "WORKER_MODEL_NAME"
    with pytest.raises(ValueError, match="process execution"):
        worker_selection({"backend": "jiuwenswarm"}, ops, worker={"execution": "acp"})

    # Validate backend + operations pass experiment _validate_roles for both liteagent and jiuwenswarm.
    target = {"backend": "liteagent", "runtime": {}}
    exp_val = {
        "worker": {"backend": "liteagent", "model_env": "WORKER_MODEL_NAME", "operations": ["ask"]},
        "orchestrator": {"use": "wallace", "operators": ops},
    }
    roles, _ = _validate_roles(exp_val, target, {}, harness("liteagent"), False, tmp_path)
    assert roles["worker"]["execution"] == "process"

    js_target = {"backend": "jiuwenswarm", "runtime": {}}
    js_val = {
        "worker": {"model_env": "WORKER_MODEL_NAME"},
        "orchestrator": {"use": "wallace", "operators": ops},
    }
    js_roles, js_worker_opts = _validate_roles(js_val, js_target, {}, harness("jiuwenswarm"), False, tmp_path)
    assert js_roles["worker"]["execution"] == "process"
    assert js_worker_opts["execution"] == "process"
    with pytest.raises(ValueError, match="container image"):
        worker_selection({"backend": "liteagent"}, ops, worker={"container_image": "my-worker:v1"})
    with pytest.raises(ValueError, match="container image"):
        worker_selection(
            {"backend": "liteagent"}, ops, worker={"execution": "process", "container_image": "my-worker:v1"}
        )


def test_critic2_recover_flushes_pending_before_mutate_branch_select_stop_and_digester_rollout() -> None:
    """Round-2 Critics 1 & 2:
    (1) _recover_archived_on_stop flushes pending_checkpoint_index BEFORE settling newly recovered evals;
    (2) branch startup checks wallace:select-stop before calling _rebuild_imported_work()/_refill();
    (3) run() preserves self._stop_reason when runtime.stop_reason() clears during BudgetExhausted;
    (4) WallaceDigester standalone rollout skips unsettled failure-scored items so real failures survive;
    (5) _verdict() handles conditions={'metrics': None} cleanly with InvalidEvaluationResult."""
    import json

    from corsi.algorithm.wallace.operators.diagnose.wallace_digester import WallaceDigester
    from corsi.contracts.validation import InvalidEvaluationResult
    from corsi.substrate.metering.llm_meter import BudgetExhausted

    # (1) pending_checkpoint_index=1 must flush BEFORE attempt-1 settles as checkpoint 2.
    tree = SearchTree(("t1",), gap=GapRules(task_episodes=1))
    tree.plant_seed("snap-seed", {"t1": Observation(Tally(1, 0), ("e-s1",))})
    d = tree.draw()
    assert d is not None
    cp_snapshots: list[tuple[int, dict[str, Any]]] = []
    run = object.__new__(_Run)
    run.root = "snap-seed"
    run.tasks = ("t1",)
    run.val_tasks = ()
    run.metric = "correct"
    run.options = normalize_config({"gap": {"task_episodes": 1}})
    run.tree = tree
    run._stop_reason = "budget_exhausted"
    run._checkpoint_dirty = False
    run.state = dict(
        phase="train",
        tree=tree.to_state(),
        work={"attempt-00000001:episode:0:1": ("episode", "attempt-00000001", "t1", 1)},
        attempts={"attempt-00000001": {"draw": d.number, "snapshot": "snap-1", "focus": ["t1"], "base": SEED}},
        batches={
            "attempt-00000001": {"snapshot": "snap-1", "tasks": {"t1": {"checkpoint": 0, "pending": 1, "episodes": []}}}
        },
        placements={},
        committed_decisions=[],
        episodes=1,
        stalled=0,
        admitted_snapshots={"snap-seed": SEED},
        admitted_hashes={},
        imported_nodes=[],
        imported_evaluations=[],
        digested=[],
        digest_records={},
        digest_queue=[],
        digest_in_flight={},
        digest_retries={},
        digest_seq=0,
        checkpoint_index=1,
        pending_checkpoint_index=1,
        pending_checkpoint_train_only=False,
    )
    run.runtime = SimpleNamespace(
        stop_reason=lambda: "budget_exhausted",
        terminal=lambda _a: None,
        finish_attempt=lambda *_a, **_kw: None,
        commit_candidate_decision=lambda *_a, **_kw: None,
        record=lambda *_a, **_kw: None,
        load_record=lambda _k: None,
        commit_round=lambda _m, idx, st, _sn: cp_snapshots.append((idx, st)),
        evaluation_report=lambda eid: {
            "evaluation_id": eid,
            "complete": True,
            "conditions": {"metrics": {"correct": {"direction": "maximize"}}},
            "items": [{"task_id": "t1", "status": "graded", "scores": {"correct": 1}}],
        },
        view=lambda sid: SimpleNamespace(snapshot_id=sid, files={}),
    )
    stream = SimpleNamespace(managed_key=lambda k: f"m:{k}")
    run.search = stream
    run._recover_archived_on_stop(stream)
    assert [idx for idx, _ in cp_snapshots] == [1, 2]
    assert "attempt-00000001" not in cp_snapshots[0][1]["placements"]
    assert "attempt-00000001" in cp_snapshots[1][1]["placements"]

    # (2) Branch startup honors wallace:select-stop before calling _rebuild_imported_work()/_refill().
    recorded_b: dict[str, Any] = {}
    select_called = {"count": 0}
    init_state = dict(run.state, work={}, attempts={}, placements={}, pending_checkpoint_index=None)
    recorded_b["wallace:select-stop"] = {"reason": "cancelled", "state": init_state}

    class _FakeStream:
        pending: list[str] = []
        queued: list[str] = []
        index = 0
        state: dict[str, Any] | None = None

        def cancel(self, _k: str) -> None:
            pass

        def drain_cancelled(self) -> None:
            pass

    rt_b = SimpleNamespace(
        config={"run_seed": 0, "primary_metric": "correct", "evaluation_options": {"repetitions": 1}},
        tasks=(SimpleNamespace(task_id="t1", split="train"),),
        view=lambda sid: SimpleNamespace(snapshot_id=sid, files={}),
        max_attempts=2,
        stop_reason=lambda: None,
        import_round=lambda _m: (1, init_state),
        load_record=lambda k: recorded_b.get(k),
        record=lambda k, v: recorded_b.__setitem__(k, v),
        work_stream=lambda *_a, **_kw: _FakeStream(),
        compute=lambda *_a, **_kw: select_called.__setitem__("count", select_called["count"] + 1),
        terminal=lambda _a: None,
        finish_selected=lambda reason, *_a, **_kw: SimpleNamespace(reason=reason),
    )
    ctx_b = SimpleNamespace(runtime=rt_b, root="snap-seed", config={"gap": {"task_episodes": 1}})
    b_run = _Run(ctx_b)
    assert select_called["count"] == 0
    assert recorded_b["wallace:initial:wallace"]["requests"] == []
    assert b_run._stop_reason == "cancelled"

    # (3) run() preserves self._stop_reason='cancelled' when runtime.stop_reason() returns None on BudgetExhausted.
    run_s = object.__new__(_Run)
    run_s.root = "snap-seed"
    run_s.tasks = ("t1",)
    run_s.val_tasks = ()
    run_s.metric = "correct"
    run_s.options = normalize_config({"gap": {"task_episodes": 1}})
    run_s.tree = SearchTree(("t1",), gap=GapRules(task_episodes=1))
    run_s.tree.plant_seed("snap-seed", {"t1": Observation(Tally(1, 0), ("e-s1",))})
    run_s._stop_reason = None
    run_s._restored_stop_state = False
    run_s._checkpoint_dirty = False
    run_s.state = dict(init_state, tree=run_s.tree.to_state())
    stop_rec: dict[str, Any] = {}

    class _CancelAfterSetStream:
        pending = ["k1"]
        queued: list[str] = []
        index = 0

        def wait_completed(self):
            run_s._stop_reason = "cancelled"
            raise BudgetExhausted("cancelled")

        def managed_key(self, k: str) -> str:
            return f"m:{k}"

        def cancel(self, _k: str) -> None:
            pass

        def drain_cancelled(self) -> None:
            pass

    run_s.search = _CancelAfterSetStream()
    run_s.runtime = SimpleNamespace(
        stop_reason=lambda: None,
        load_record=lambda k: stop_rec.get(k),
        record=lambda k, v: stop_rec.__setitem__(k, v),
        terminal=lambda _a: None,
        finish_selected=lambda reason, *_a, **_kw: SimpleNamespace(reason=reason),
    )
    out_s = run_s.run()
    assert stop_rec["wallace:stop"]["reason"] == "cancelled"
    assert out_s.reason == "cancelled"

    # (4) Standalone WallaceDigester rollout skips unsettled failure item so real failure for same task survives.
    seen_calls: list[str] = []

    class _StubLLM:
        def invoke(self, *_a, **_kw):
            seen_calls.append("called")
            return SimpleNamespace(content="summary", response_metadata={})

        async def ainvoke(self, *_a, **_kw):
            seen_calls.append("called")
            return SimpleNamespace(content="summary", response_metadata={})

    digester = WallaceDigester(digester_concurrency=1)
    dig_req = SimpleNamespace(
        parent=SimpleNamespace(snapshot_id="snap-seed"),
        rollout={
            "conditions": {"require_all_graded": False, "require_all_attempted": False},
            "items": [
                {"task_id": "t1", "status": "cancelled", "score_source": "failure", "scores": {"correct": 0}},
                {
                    "task_id": "t1",
                    "status": "graded",
                    "scores": {"correct": 0},
                    "calls": [{"stage": "execute", "result": {"output": {"task_prompt": "q", "answer": "bad"}}}],
                },
            ],
        },
        stage_notes={"wallace_primary_metric": "correct"},
    )
    dig_report = digester.run(dig_req, SimpleNamespace(llm=_StubLLM(), models={}, record=lambda *_a: None, config={}))
    dig_plan = json.loads(dig_report.plan)
    assert len(dig_plan["succeeded"]) == 1
    assert dig_plan["succeeded"][0]["task_id"] == "t1"
    assert dig_plan["succeeded"][0]["passed_episode"] == ""

    # (5) _verdict() handles conditions={'metrics': None} with InvalidEvaluationResult instead of AttributeError.
    run_v = object.__new__(_Run)
    run_v.metric = "correct"
    run_v.search = SimpleNamespace(managed_key=lambda k: f"m:{k}")
    bad_v = SimpleNamespace(
        key="k1",
        value={"evaluation_id": "m:k1", "complete": True, "conditions": {"metrics": None}, "items": []},
    )
    with pytest.raises(InvalidEvaluationResult, match="maximized"):
        run_v._verdict(bad_v, "t1")


def test_upstream_318511c2_migration_bind_host_api_base_env_and_isolated_plan(tmp_path, monkeypatch) -> None:
    """Migration regression tests against upstream/develop 318511c2:
    (1) bind_host_environments() skips metered Wallace Workers even for external backends with environment_default;
    (2) _agent_core_client_config() translates base_url_env -> api_base_env, accepts api_base_env, and rejects mixes;
    (3) preview_plan_isolated() and review_sections() succeed on SearchQA Wallace variant and recipe.yaml;
    (4) AgentCoreClient.normalize_config() enforces mutual exclusivity for model/model_env and api_base/api_base_env."""
    from pathlib import Path

    from corsi.application.harness import _agent_core_client_config, bind_host_environments
    from corsi.application.plan import preview_plan_isolated, review_sections
    from corsi.substrate.configuration import ConfigurationError
    from corsi.substrate.metering.model_client import AgentCoreClient

    # (1) bind_host_environments must NOT inject worker["environment"] for metered Wallace Workers.
    sentinel_dir = str(tmp_path / "jw-env")
    monkeypatch.setenv("CORSI_JIUWENSWARM_BIN_DIR", sentinel_dir)
    bins = tmp_path / "jw-env" / "bin"
    bins.mkdir(parents=True)
    (bins.parent / "pyvenv.cfg").touch()
    (bins / "python").touch(mode=0o755)
    (bins / "jiuwenswarm-app").touch(mode=0o755)
    (bins / "jiuwenswarm-acp").touch(mode=0o755)
    cfg_wallace = {
        "target": {"backend": "liteagent", "runtime": {}},
        "worker": {"backend": "jiuwenswarm", "model_env": "WORKER_MODEL_NAME"},
        "loop": {"max_attempts": 1},
        "evaluation": {"benchmark": {"use": "searchqa", "profile": "smoke"}},
        "orchestrator": {
            "use": "wallace",
            "operators": {"optimize": {"use": "wallace_agent_proposer", "config": {}}},
        },
    }
    bind_host_environments(cfg_wallace, operation="run")
    assert "environment" not in cfg_wallace["worker"]

    # (2) _agent_core_client_config translates base_url_env -> api_base_env and rejects ambiguous combinations.
    from_base = _agent_core_client_config({"base_url_env": "MY_BASE", "model_env": "MY_MODEL"})
    assert from_base["api_base_env"] == "MY_BASE"
    assert "base_url_env" not in from_base
    from_api = _agent_core_client_config({"api_base_env": "API_BASE_VAR"})
    assert from_api["api_base_env"] == "API_BASE_VAR"
    with pytest.raises(ValueError, match="at most one"):
        _agent_core_client_config({"api_base_env": "A", "base_url_env": "B"})
    with pytest.raises(ValueError, match="at most one"):
        _agent_core_client_config({"api_base": "https://a.invalid/v1", "api_base_env": "A"})

    # (3) preview_plan_isolated() and review_sections() work on SearchQA Wallace variant and preset: wallace YAML.
    repo_root = Path(__file__).resolve().parents[4]
    searchqa_preview = preview_plan_isolated(repo_root / "examples/searchqa/variants/liteagent-searchqa-wallace.yaml")
    assert searchqa_preview["plan"]["orchestrator"]["use"] == "wallace"
    assert review_sections(searchqa_preview["plan"])["orchestrator"]["use"] == "wallace"
    preset_yaml = tmp_path / "wallace_preset_isolated.yaml"
    preset_yaml.write_text(
        "name: wallace-isolated\n"
        "target:\n"
        "  kind: agent\n"
        "  backend: liteagent\n"
        "worker:\n"
        "  api_base_env: MY_ISOLATED_BASE_URL\n"
        "  model_env: MY_ISOLATED_MODEL\n"
        "orchestrator:\n"
        "  preset: wallace\n"
        "evaluation:\n"
        "  benchmark:\n"
        "    use: searchqa\n"
        "    profile: smoke\n",
        encoding="utf-8",
    )
    recipe_preview = preview_plan_isolated(preset_yaml)
    assert recipe_preview["plan"]["orchestrator"]["use"] == "wallace"
    assert recipe_preview["plan"]["model_and_budget"]["worker_model"]["api_base_env"] == "MY_ISOLATED_BASE_URL"
    assert review_sections(recipe_preview["plan"])["orchestrator"]["use"] == "wallace"

    # (4) AgentCoreClient.normalize_config enforces exclusivity on model/model_env and api_base/api_base_env.
    norm_env = AgentCoreClient.normalize_config(
        {
            "client_provider": "OpenAI",
            "api_key_env": "TEST_KEY",
            "api_base_env": "TEST_BASE",
            "model_env": "TEST_MODEL",
        },
        base_dir=tmp_path,
    )
    assert "model" not in norm_env and "api_base" not in norm_env
    assert norm_env["api_base_env"] == "TEST_BASE"
    with pytest.raises(ConfigurationError, match="model"):
        AgentCoreClient.normalize_config(
            {
                "client_provider": "OpenAI",
                "api_key_env": "TEST_KEY",
                "api_base_env": "TEST_BASE",
                "model": "gpt-test",
                "model_env": "TEST_MODEL",
            },
            base_dir=tmp_path,
        )
    with pytest.raises(ConfigurationError, match="api_base"):
        AgentCoreClient.normalize_config(
            {
                "client_provider": "OpenAI",
                "api_key_env": "TEST_KEY",
                "api_base": "https://example.org/v1",
                "api_base_env": "TEST_BASE",
                "model_env": "TEST_MODEL",
            },
            base_dir=tmp_path,
        )


@pytest.mark.parametrize("bad_opts", [{"api_base_env": ""}, {"base_url_env": ""}, {"api_base_env": False}])
def test_migration_round1_falsy_api_base_env_rejected(tmp_path, bad_opts) -> None:
    """F4: _agent_core_client_config() preserves falsy api_base_env/base_url_env so normalize_config rejects them."""
    from corsi.application.harness import _agent_core_client_config
    from corsi.substrate.configuration import ConfigurationError
    from corsi.substrate.metering.model_client import AgentCoreClient

    cfg = _agent_core_client_config(bad_opts)
    expected = bad_opts["api_base_env"] if "api_base_env" in bad_opts else bad_opts["base_url_env"]
    assert cfg["api_base_env"] == expected
    with pytest.raises(ConfigurationError):
        AgentCoreClient.normalize_config(cfg, base_dir=tmp_path)


def test_migration_round1_critic_fixes(tmp_path, monkeypatch, caplog) -> None:
    """Regression tests for all Round-1 migration critic findings on fix/wallace-pr."""
    import asyncio
    import json
    import logging
    import subprocess
    import urllib.request

    from corsi.algorithm.wallace.digester.cleaner import CleanedRun, RunOutcome, Step
    from corsi.algorithm.wallace.digester.digesters import DigesterSwarm
    from corsi.algorithm.wallace.measurement import is_settled_failure_item
    from corsi.algorithm.wallace.proposer.model_bridge import error_message
    from corsi.application.doctor_probes import ModelProbe
    from corsi.application.experiment import load_experiment
    from corsi.application.plan import preview_plan_isolated, review_sections
    from corsi.application.recipe.loader import ConfigLoadError
    from corsi.application.recipe.resolver import worker_defaults
    from corsi.kernel.dispatch.preflight import environment_checks
    from corsi.substrate.metering.model_client import AgentCoreClient

    # F1: worker_defaults() must not inject conflicting base_url_env/model_env when api_base_env is set.
    defaults = worker_defaults(
        "liteagent",
        {"api_base_env": "MY_BASE", "model_env": "MY_MODEL"},
        operators={"optimize": {"use": "wallace_agent_proposer", "config": {}}},
    )
    assert "base_url_env" not in defaults
    assert "model_env" not in defaults
    preset_yaml = tmp_path / "wallace_api_base_env.yaml"
    preset_yaml.write_text(
        "name: wallace-api-base-env\n"
        "target:\n"
        "  kind: agent\n"
        "  backend: liteagent\n"
        "worker:\n"
        "  api_base_env: MY_BASE\n"
        "  model_env: MY_MODEL\n"
        "orchestrator:\n"
        "  preset: wallace\n"
        "evaluation:\n"
        "  benchmark:\n"
        "    use: searchqa\n"
        "    profile: smoke\n",
        encoding="utf-8",
    )
    loaded = load_experiment(preset_yaml)
    assert loaded["config"]["worker"]["api_base_env"] == "MY_BASE"
    assert "base_url_env" not in loaded["config"]["worker"]
    isolated = preview_plan_isolated(preset_yaml)
    assert isolated["plan"]["model_and_budget"]["worker_model"]["api_base_env"] == "MY_BASE"

    # F2: ModelProbe.request() reads api_base_env when api_base is absent.
    captured_urls: list[str] = []

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self, _limit=-1):
            return b'{"choices": [{}]}'

    class _FakeOpener:
        def open(self, req, timeout=0):
            _ = timeout
            captured_urls.append(req.full_url)
            return _FakeResp()

    monkeypatch.setenv("PROBE_K", "probe-secret")
    monkeypatch.setenv("PROBE_B", "https://probe.invalid/v1")
    monkeypatch.setenv("PROBE_M", "probe-model")
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_a: _FakeOpener())
    probe_result = ModelProbe.request({"api_key_env": "PROBE_K", "api_base_env": "PROBE_B", "model_env": "PROBE_M"})
    assert probe_result["requests"] == 1
    assert captured_urls == ["https://probe.invalid/v1/chat/completions"]

    # F3: preflight environment_checks() enforces api_base_env in model.credentials.
    pf_cfg = {
        "worker": {
            "client": {
                "module": "corsi.substrate.metering.model_client",
                "name": "AgentCoreClient",
                "config": {
                    "client_provider": "OpenAI",
                    "api_key_env": "PROBE_K",
                    "api_base_env": "MISSING_API_BASE_VAR",
                    "model_env": "PROBE_M",
                },
            }
        }
    }
    monkeypatch.delenv("MISSING_API_BASE_VAR", raising=False)
    checks_fail = environment_checks(pf_cfg, include_host=False)
    cred_fail = next(c for c in checks_fail if c["id"] == "model.credentials")
    assert cred_fail["status"] == "fail"
    assert cred_fail["evidence"]["MISSING_API_BASE_VAR"] is False
    monkeypatch.setenv("MISSING_API_BASE_VAR", "https://probe.invalid/v1")
    checks_pass = environment_checks(pf_cfg, include_host=False)
    cred_pass = next(c for c in checks_pass if c["id"] == "model.credentials")
    assert cred_pass["status"] == "pass"
    assert cred_pass["evidence"]["MISSING_API_BASE_VAR"] is True

    # F6: error_message(), DigesterSwarm failure logs, and preview_plan_isolated() redact custom secrets & URL creds.
    secret = "custom-super-secret-xyz"
    monkeypatch.setenv("CUSTOM_API_KEY", secret)
    redacted_msg = error_message(RuntimeError(f"failed {secret} https://u:pw@host.invalid/v1"))
    assert secret not in redacted_msg
    assert "u:pw" not in redacted_msg

    cleaned = CleanedRun(
        outcome=RunOutcome(task_id="t1", resolved=False, score=0.0, reason="wrong", result_type="answer"),
        source="trace",
        system_prompt="sys",
        steps=(Step("S001", "tool", tool="search", text="wrong result"),),
        test_log=None,
    )

    class _FakeDb:
        def __init__(self, *, fail_put: bool = False):
            self.fail_put = fail_put

        async def get(self, *_a, **_kw):
            return None

        async def put(self, *_a, **_kw):
            if self.fail_put:
                raise RuntimeError(f"db put boom {secret}")

    async def _fail_cut(_msgs):
        raise RuntimeError(f"cut boom {secret}")

    async def _fail_summary_call(_msgs):
        raise RuntimeError(f"summary boom {secret}")

    def _make_cut_and_summary(*, summary_reply: str | None = None, fail_summary: bool = False):
        calls = [0]

        async def _chat(_msgs):
            calls[0] += 1
            if calls[0] == 1:
                return '{"cuts": [], "no_signal": [], "actions": {}}'
            if fail_summary:
                raise RuntimeError(f"summary boom {secret}")
            return summary_reply or "short summary"

        return _chat

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        swarm_cut = DigesterSwarm(chat=_fail_cut, db_conn=_FakeDb())
        with pytest.raises(RuntimeError, match="cut boom"):
            asyncio.run(swarm_cut.digest_one("n1", "t1", cleaned))
        swarm_sum = DigesterSwarm(chat=_make_cut_and_summary(fail_summary=True), db_conn=_FakeDb(), summary_chars=20)
        with pytest.raises(RuntimeError, match="summary boom"):
            asyncio.run(swarm_sum.digest_one("n1", "t1", cleaned))
        swarm_put = DigesterSwarm(chat=_make_cut_and_summary(), db_conn=_FakeDb(fail_put=True))
        with pytest.raises(RuntimeError, match="db put boom"):
            asyncio.run(swarm_put.digest_one("n1", "t1", cleaned))
        swarm_sum_direct = DigesterSwarm(chat=_fail_summary_call, db_conn=_FakeDb(), summary_chars=5)
        with pytest.raises(RuntimeError, match="summary boom"):
            asyncio.run(swarm_sum_direct._summarize("digest text", None, passed=False, harness_use=()))
    assert "[DigesterSwarm] cut failed" in caplog.text
    assert "[DigesterSwarm] summary failed" in caplog.text
    assert "[DigesterSwarm] summary call failed" in caplog.text
    assert "[DigesterSwarm] db put failed" in caplog.text
    assert secret not in caplog.text

    def _fake_worker_fail(*_a, **_kw):
        return SimpleNamespace(
            returncode=1,
            stdout=json.dumps({"ok": False, "error_type": "ValueError", "error": f"boom {secret}"}).encode(),
            stderr=b"",
        )

    monkeypatch.setattr(subprocess, "run", _fake_worker_fail)
    with pytest.raises(ConfigLoadError) as exc_info:
        preview_plan_isolated(preset_yaml)
    assert secret not in str(exc_info.value)

    # F7: review_sections() surfaces literal model, model_name, and worker_models while keeping empty {} as None.
    base_plan = {
        "algorithm": {"strategy": "wallace", "preset": "wallace", "maturity": "Beta"},
        "orchestrator": {"use": "wallace", "display_name": "Wallace", "custom": False},
        "target": {"kind": "agent", "backend": "liteagent"},
        "scope": {"editable": ["prompts/**"], "readonly": [], "scope_limit": "none"},
        "evaluation": {"benchmark": "searchqa", "variant": None, "counts": None},
        "environment": {"execution": "process", "images": [], "broker_required": False},
        "model_and_budget": {
            "target_model": {"model": "target-literal"},
            "worker_model": {"model_name": "worker-named"},
            "worker_models": {
                "research": {"model": "gpt-4o-mini"},
                "digester": {"model_env": "DIGESTER_MODEL"},
            },
            "loop": {"max_attempts": 2},
            "budget": {},
        },
        "provenance": {},
    }
    rs_full = review_sections(base_plan)["model_and_budget"]
    assert rs_full["target"] == "target-literal"
    assert rs_full["worker"] == "worker-named"
    assert rs_full["worker_models"] == {"digester": "DIGESTER_MODEL", "research": "gpt-4o-mini"}
    empty_plan = dict(
        base_plan,
        model_and_budget={"target_model": {}, "worker_model": {}, "loop": {"max_attempts": 1}, "budget": {}},
    )
    rs_empty = review_sections(empty_plan)["model_and_budget"]
    assert rs_empty["target"] is None
    assert rs_empty["worker"] is None
    assert "worker_models" not in rs_empty

    # F8: AgentCoreClient rejects whitespace literal model/api_base without mentioning None.
    with pytest.raises(ValueError) as model_exc:
        AgentCoreClient(
            client_provider="OpenAI",
            api_key_env="PROBE_K",
            model="   ",
            api_base="https://example.org/v1",
        )
    assert "model" in str(model_exc.value).lower() and "None" not in str(model_exc.value)
    with pytest.raises(ValueError) as base_exc:
        AgentCoreClient(
            client_provider="OpenAI",
            api_key_env="PROBE_K",
            model="valid-model",
            api_base="   ",
        )
    assert "api_base" in str(base_exc.value).lower() and "None" not in str(base_exc.value)

    # F9: is_settled_failure_item() does not treat grade-stage errors as settled model failures.
    assert (
        is_settled_failure_item(
            {"require_all_attempted": True},
            {"status": "error", "failed_stage": "grade", "score_source": "failure"},
        )
        is False
    )
    assert (
        is_settled_failure_item(
            {"require_all_attempted": True},
            {"status": "error", "failed_stage": "execute", "score_source": "failure"},
        )
        is True
    )
