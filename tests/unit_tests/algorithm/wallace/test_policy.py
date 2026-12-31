# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for Wallace RSI search policy, config, search tree rendering, and lineage."""

from __future__ import annotations

from pathlib import Path
from random import Random

import pytest

from corsi.algorithm.wallace.config import normalize_config, prepare, validate_loop
from corsi.algorithm.wallace.lineage import compute_node_diff, lineage_payload
from corsi.algorithm.wallace.measurement import GapRules, Tally, measurement_step, triage_checkpoints
from corsi.algorithm.wallace.sampling import SamplingRules, sample_focus
from corsi.algorithm.wallace.search_tree import draw_node_id, render_search_tree, tree_view
from corsi.algorithm.wallace.selection import finalists, rank_finalists
from corsi.algorithm.wallace.tree import BLANK_ROOT, SEED, Observation, PlacementRules, SearchTree

pytestmark = pytest.mark.unit


def _obs(passes: int, measured: int = 4, prefix: str = "e") -> Observation:
    ids = tuple(f"{prefix}:{idx}" for idx in range(measured))
    return Observation(Tally(measured=measured, passes=passes), ids)


def test_triage_measurement_step_inherits_or_escalates():
    rules = GapRules(task_episodes=4, strictness=0.8, first_checkpoint=0.25, triage_tolerance=0.5)
    assert rules.gain_gap == 2 and rules.pass_threshold == 3
    parent_all = Tally(measured=4, passes=4)
    step1 = measurement_step(rules, Tally(), parent=parent_all)
    assert step1.checkpoint == 1 and step1.request == 1
    assert measurement_step(rules, Tally(1, 1), parent=parent_all, checkpoint=1).inherit is True
    step_fail = measurement_step(rules, Tally(1, 0), parent=parent_all, checkpoint=1)
    assert step_fail.inherit is False and step_fail.checkpoint == 4 and step_fail.request == 3

    parent_half = Tally(measured=4, passes=2)
    step_half = measurement_step(rules, Tally(), parent=parent_half)
    assert step_half.checkpoint == 2 and step_half.request == 2
    assert measurement_step(rules, Tally(2, 1), parent=parent_half, checkpoint=2).inherit is True


def test_gap_rules_7fc5e77b_derived_checkpoints_tolerance_and_harmonic_verdict():
    from corsi.algorithm.wallace.measurement import triage_keeps
    from corsi.substrate.configuration import ConfigurationError

    # Derived gain_gap / pass_threshold across R=1, 4, 8, 10, 100.
    expected = {1: (1, 1), 4: (2, 3), 8: (2, 7), 10: (3, 8), 100: (8, 93)}
    for episodes, (exp_gap, exp_pass) in expected.items():
        rules = GapRules(task_episodes=episodes)
        assert (rules.gain_gap, rules.pass_threshold) == (exp_gap, exp_pass)

    # Derived keys are refused in config.
    with pytest.raises(ConfigurationError, match="derived"):
        normalize_config({"gap": {"task_episodes": 4, "gain_gap": 2}})
    with pytest.raises(ConfigurationError, match="derived"):
        normalize_config({"gap": {"task_episodes": 4, "pass_threshold": 2}})

    # Fractional halving triage ladder.
    assert triage_checkpoints(GapRules(task_episodes=4)) == (1, 2, 4)
    assert triage_checkpoints(GapRules(task_episodes=6)) == (2, 3, 6)
    assert triage_checkpoints(GapRules(task_episodes=8)) == (2, 4, 8)
    assert triage_checkpoints(GapRules(task_episodes=10)) == (3, 5, 10)
    assert triage_checkpoints(GapRules(task_episodes=100)) == (25, 50, 100)

    # Tightening tolerance: 1/3 vs 7/10 fails at R=10, 0/0 parent refuses inheritance.
    r10 = GapRules(task_episodes=10)
    assert triage_keeps(Tally(0, 0), 0, 3, r10) is False
    assert triage_keeps(Tally(10, 7), 1, 3, r10) is False
    assert triage_keeps(Tally(4, 1), 0, 1, GapRules(task_episodes=4)) is True

    # Harmonic-mean verdict when episode counts differ.
    r4 = GapRules(task_episodes=4)
    assert r4.verdict(Tally(4, 4), Tally(1, 1)) == "equal"
    assert r4.verdict(Tally(4, 3), Tally(2, 1)) == "equal"
    assert r4.verdict(Tally(4, 1), Tally(2, 2)) == "gained"
    assert r4.verdict(Tally(2, 2), Tally(2, 1)) == "lost"
    assert r4.verdict(Tally(4, 2), Tally(0, 0)) == "lost"
    # Unequal sample sizes with equal rates must NEVER report a gain regardless of strictness.
    r_low = GapRules(task_episodes=4, strictness=0.25)
    assert r_low.verdict(Tally(2, 1), Tally(4, 2)) == "equal"
    assert r_low.verdict(Tally(4, 2), Tally(2, 1)) == "equal"
    assert GapRules(task_episodes=4, strictness=0.4).verdict(Tally(1, 1), Tally(2, 2)) == "equal"
    assert GapRules(task_episodes=4, strictness=0.4).verdict(Tally(2, 2), Tally(1, 1)) == "equal"
    assert GapRules(task_episodes=4, strictness=10.0).verdict(Tally(2, 0), Tally(4, 4)) == "gained"
    assert GapRules(task_episodes=4, strictness=10.0).verdict(Tally(4, 4), Tally(2, 0)) == "lost"
    assert r4.passed(Tally(8, 3)) is False
    assert GapRules(task_episodes=8).passed(Tally(8, 3)) is False
    assert GapRules(task_episodes=8).passed(Tally(8, 7)) is True


def test_focus_sampling_decays_picked_tasks():
    rules = SamplingRules(focus_split=2.0, max_focus_tasks=1)
    picks = {"t1": 3, "t2": 0}
    counts = {"t1": 0, "t2": 0}
    for seed in range(30):
        (picked,) = sample_focus(["t1", "t2"], picks, rules, Random(seed))
        counts[picked] += 1
    assert counts["t2"] > counts["t1"]


def test_tree_climb_blank_root_gate_and_state_roundtrip():
    tasks = ("t1", "t2", "t3", "t4")
    tree = SearchTree(tasks, placement=PlacementRules(blank_root_net_passes=2))
    tree.plant_seed("snap-seed", {t: _obs(3 if t == "t1" else 0) for t in tasks})

    draw1 = tree.draw()
    assert draw1 is not None and draw1.derived_from == SEED
    place1 = tree.place(
        draw1.number,
        draw_node_id(draw1.number),
        "snap-1",
        {"t1": _obs(3), "t2": _obs(3), "t3": _obs(0), "t4": _obs(0)},
    )
    assert place1.node.placed_under == SEED and not place1.node.dead and not place1.climbed

    # Climb above place1 (loses t2 vs place1, but loses nothing vs seed and gains t3).
    draw2 = tree.draw()
    assert draw2 is not None
    tree._open[draw2.number] = type(draw2)(draw2.number, place1.node.node_id, draw2.focus_tasks, draw2.priority)
    place2 = tree.place(
        draw2.number,
        draw_node_id(draw2.number),
        "snap-2",
        {"t1": _obs(3), "t2": _obs(0), "t3": _obs(3), "t4": _obs(0)},
    )
    assert place2.node.placed_under == SEED and place2.climbed and not place2.node.dead

    # Fails Blank-root gate (loses t1 vs seed and only net +1 pass).
    draw3 = tree.draw()
    assert draw3 is not None
    tree._open[draw3.number] = type(draw3)(draw3.number, place1.node.node_id, draw3.focus_tasks, draw3.priority)
    place3 = tree.place(
        draw3.number,
        draw_node_id(draw3.number),
        "snap-3",
        {"t1": _obs(0), "t2": _obs(0), "t3": _obs(3), "t4": _obs(3)},
    )
    assert place3.node.placed_under == BLANK_ROOT and place3.node.dead

    restored = SearchTree.from_state(tree.to_state())
    assert len(restored.nodes) == len(tree.nodes)
    assert restored.node(place3.node.node_id).dead is True


def test_selection_weighted_held_out_beats_overfitted_train():
    tasks = ("t1", "t2")
    tree = SearchTree(tasks)
    seed = tree.plant_seed("s0", {"t1": _obs(0), "t2": _obs(0)})
    d1 = tree.draw()
    n1 = tree.place(d1.number, draw_node_id(d1.number), "s1", {"t1": _obs(4), "t2": _obs(4)}).node
    d2 = tree.draw()
    n2 = tree.place(d2.number, draw_node_id(d2.number), "s2", {"t1": _obs(4), "t2": _obs(0)}).node
    entrants = finalists(seed, tree.live_nodes, top_k=2)
    assert [n.node_id for n in entrants] == [SEED, n1.node_id, n2.node_id]

    held_out = {
        SEED: {"v1": Tally(4, 2), "v2": Tally(4, 2)},
        n1.node_id: {"v1": Tally(4, 0), "v2": Tally(4, 0)},  # overfitted
        n2.node_id: {"v1": Tally(4, 4), "v2": Tally(4, 4)},  # generalizes
    }
    ranked = rank_finalists(seed, entrants[1:], held_out, training_weight=0.25)
    assert ranked[0].node_id == n2.node_id


def test_search_tree_uses_unified_attempt_ids_and_lineage_regenerates_climbed_diff():
    tasks = ("t1", "t2")
    tree = SearchTree(tasks)
    tree.plant_seed("snap-seed", {"t1": _obs(1), "t2": _obs(0)})
    d1 = tree.draw()
    nid1 = draw_node_id(d1.number)
    p1 = tree.place(d1.number, nid1, "snap-1", {"t1": _obs(4), "t2": _obs(0)})
    d2 = tree.draw()
    view = tree_view(tree, {nid1: dict(reason=p1.reason)})
    rendered = render_search_tree(view, derived_from_id=d2.derived_from, draw=d2.number, max_chars=4000)
    assert draw_node_id(d2.number) in rendered
    assert "c000" not in rendered
    assert nid1 in rendered

    class _FakeView:
        def __init__(self, files):
            self.files = files

    class _FakeRuntime:
        def __init__(self):
            self._views = {
                "snap-seed": _FakeView({"prompts/system.md": b"seed\n"}),
                "snap-1": _FakeView({"prompts/system.md": b"child1\n"}),
                "snap-2": _FakeView({"prompts/system.md": b"climbed\n"}),
            }

        def view(self, snapshot_id):
            return self._views[snapshot_id]

        def artifact(self, key, name, max_bytes=None):
            return dict(hypothesis="hyp", explanation="exp")

    # Simulate a climbed node under seed derived from nid1.
    tree._open[d2.number] = type(d2)(d2.number, nid1, d2.focus_tasks, d2.priority)
    nid2 = draw_node_id(d2.number)
    tree.place(d2.number, nid2, "snap-2", {"t1": _obs(1), "t2": _obs(4)})
    runtime = _FakeRuntime()
    diff = compute_node_diff(runtime, tree, tree.node(nid2), "opt2")
    assert "--- seed/prompts/system.md" in diff
    assert "+climbed" in diff

    payload = lineage_payload(tree, nid2, tasks, attempts={nid2: dict(optimize_key="opt2")}, runtime=runtime)
    assert len(payload) == 2
    assert payload[0]["is_root"] is True and payload[0]["snapshot_id"] == "snap-seed"
    assert payload[1]["hypothesis"] == "hyp" and "+climbed" in payload[1]["diff"]


def test_config_validation():
    cfg = normalize_config({"proposal_concurrency": 2, "window_size": 2, "held_out_episodes": 2, "held_out_top_k": 5})
    assert cfg["held_out_episodes"] == 2
    assert cfg["held_out_top_k"] == 5
    assert cfg["digester_concurrency"] == 8
    with pytest.raises(ValueError):
        validate_loop(cfg, {"scheduling": {"quotas": {"search": {"frontier": 1}, "compute": {"slots": 1}}}})
    # F-15: window_size > proposal_concurrency must also require frontier/slots >= window_size.
    cfg_wide = normalize_config({"proposal_concurrency": 1, "window_size": 3})
    with pytest.raises(ValueError, match="frontier"):
        validate_loop(cfg_wide, {"scheduling": {"quotas": {"search": {"frontier": 2}, "compute": {"slots": 3}}}})
    validate_loop(cfg_wide, {"scheduling": {"quotas": {"search": {"frontier": 3}, "compute": {"slots": 3}}}})


def test_inherited_count_provenance_and_roundtrip():
    tasks = ("t1", "t2")
    tree = SearchTree(tasks, gap=GapRules(task_episodes=4))
    tree.plant_seed(
        "snap-seed",
        {
            "t1": Observation(Tally(4, 4), ("seed-t1-e1", "seed-t1-e2")),
            "t2": Observation(Tally(4, 0), ("seed-t2-e1",)),
        },
    )
    draw = tree.draw()
    nid = draw_node_id(draw.number)
    outcome = tree.place(
        draw.number,
        nid,
        "snap-1",
        {
            "t1": Observation(Tally(1, 1), ("cand-t1-e1",)),
            "t2": Observation(Tally(4, 4), ("cand-t2-e1",)),
        },
        inherited=["t1"],
    )
    assert outcome.node.placed_under == SEED
    assert not outcome.node.dead
    ev_t1 = outcome.node.evidence["t1"]
    ev_t2 = outcome.node.evidence["t2"]
    assert ev_t1.count_source == SEED
    assert ev_t1.effective.tally == Tally(4, 4)
    assert ev_t1.observed.tally == Tally(1, 1)
    assert ev_t2.count_source == nid
    assert ev_t2.effective.tally == Tally(4, 4)

    restored = SearchTree.from_state(tree.to_state())
    assert restored.node(nid).evidence["t1"].count_source == SEED
    assert restored.node(nid).evidence["t1"].observed.tally == Tally(1, 1)
    assert restored.node(nid).evidence["t1"].effective.tally == Tally(4, 4)


def test_shipped_recipe_loads_on_single_cpu_host():

    import yaml

    raw = yaml.safe_load(Path("corsi/algorithm/wallace/recipe.yaml").read_text(encoding="utf-8"))
    cfg = normalize_config(raw["orchestrator"]["config"])
    assert cfg["proposal_concurrency"] == 1
    assert cfg["window_size"] == 1
    validate_loop(
        cfg,
        {"scheduling": {"quotas": {"search": {"frontier": 1}, "compute": {"slots": 1}}}},
    )


def test_all_inconclusive_seed_raises_invalid_evaluation():
    from corsi.algorithm.wallace.orchestrator import InvalidEvaluationResult, _Run

    run = object.__new__(_Run)
    run.state = {
        "batches": {
            SEED: {
                "snapshot": "snap-seed",
                "tasks": {"t1": {"episodes": [(1, None, None), (2, None, None)], "inherit": False}},
            }
        }
    }
    with pytest.raises(InvalidEvaluationResult, match="no measured episodes"):
        run._settle(SEED)


def test_searchqa_wallace_example_yaml_loads_cleanly():

    from corsi.application.experiment import load_experiment
    from tests.support.paths import PROJECT

    path = Path(PROJECT) / "examples/searchqa/variants/liteagent-searchqa-wallace.yaml"
    experiment = load_experiment(path)
    config = experiment.get("config", experiment)
    assert config["orchestrator"]["use"] == "wallace"
    assert config["orchestrator"]["config"]["proposal_concurrency"] == 2
    assert config["orchestrator"]["config"]["window_size"] == 2
    assert config["loop"]["scheduling"]["quotas"]["search"]["frontier"] == 2
    assert config["loop"]["scheduling"]["quotas"]["compute"]["slots"] == 2
    assert set(config["orchestrator"]["operators"]) == {"select", "diagnose", "optimize", "filter"}


def test_wallace_method_overlay_binds_optimize_and_filter():
    from copy import deepcopy

    from corsi.application.evolution import compile_policy
    from corsi.application.experiment import load_experiment
    from corsi.application.harness import effective_resource_profile, resource_declaration
    from corsi.application.native_methods import (
        NORMAL_ENDINGS,
        completed,
        configure,
        method_recipe,
        uses_method_flow,
    )
    from corsi.harness.registry import harness
    from tests.support.paths import PROJECT

    path = Path(PROJECT) / "examples/searchqa/variants/liteagent-searchqa-wallace.yaml"
    config = deepcopy(load_experiment(path)["config"])
    config["orchestrator"] = {
        "use": "wallace",
        "config": {},
        "operators": {"filter": {"config": {"layout": "liteagent"}}},
    }
    defaults = configure(config, method="wallace")
    selected = harness(config["target"]["backend"])
    profile = effective_resource_profile(config["target"], config.get("scope"))
    declarations = resource_declaration(selected, config["target"].get("components"), profile=profile)
    _, operators = compile_policy(
        config,
        selected.no_access,
        declarations,
        instruction_file=selected.instruction_file,
        evolution_paths=selected.evolution_paths,
        backend=config["target"]["backend"],
        method_operators=defaults,
        warnings=None,
    )
    assert operators["select"]["name"] == "WallaceWRSSelector"
    assert operators["diagnose"]["name"] == "WallaceDigester"
    assert operators["optimize"]["name"] == "WallaceAgentProposer"
    assert operators["filter"]["name"] == "WallacePackageGuard"
    assert operators["filter"]["config"]["layout"] == "liteagent"
    assert operators["filter"]["config"]["resource_policy"] == "code"
    assert uses_method_flow("wallace", config["orchestrator"]) is True
    assert set(method_recipe("wallace")["orchestrator"]["operators"]) == {
        "select",
        "diagnose",
        "optimize",
        "filter",
    }
    assert NORMAL_ENDINGS["wallace"] == ("wallace_search_done",)
    assert (
        completed(
            {"complete_read": True, "selected_version": "snap-1", "reason": "wallace_search_done"},
            recipe=config,
        )
        is True
    )
    assert (
        completed(
            {"complete_read": True, "selected_version": "snap-1", "reason": "unexpected_stop"},
            recipe=config,
        )
        is False
    )


def test_wallace_wrs_selector_determinism_and_fallback():
    from types import SimpleNamespace

    from corsi.algorithm.wallace.operators.select.wallace_wrs_selector import WallaceWRSSelector
    from corsi.contracts.models import VersionSummary

    selector = WallaceWRSSelector()
    assert selector.normalize_config({}, base_dir=None) == {}

    tasks = ("t1", "t2")
    tree = SearchTree(tasks)
    tree.plant_seed("snap-seed", {"t1": _obs(0), "t2": _obs(0)})
    d1 = tree.draw()
    n1 = tree.place(d1.number, draw_node_id(d1.number), "snap-1", {"t1": _obs(4), "t2": _obs(0)}).node
    standings, seed_rate, _, drawable = tree.standings_and_weights()
    versions = tuple(VersionSummary(n.snapshot_id) for n in drawable)
    from dataclasses import asdict

    ctx = SimpleNamespace(
        call_id="attempt-00000002",
        inputs={
            "wallace_standings": [asdict(s) for s in standings],
            "wallace_seed_pass_rate": seed_rate,
            "wallace_sampling": asdict(tree.sampling),
            "wallace_draw_seed": "42:2",
            "wallace_snapshot_nodes": {n.snapshot_id: n.node_id for n in drawable},
        },
    )
    sel1 = selector.select(versions, (), ctx)
    sel2 = selector.select(versions, (), ctx)
    assert sel1.parent_id == sel2.parent_id
    assert sel1.parent_id in {"snap-seed", n1.snapshot_id}

    fallback = selector.select(versions, (), SimpleNamespace(call_id="c1", inputs={}))
    assert fallback.parent_id in {"snap-seed", n1.snapshot_id}


def test_single_run_seed_held_out_failures_and_selection_status():
    from types import SimpleNamespace

    from corsi.algorithm.wallace.orchestrator import _Run
    from corsi.substrate.configuration import ConfigurationError

    # W-053: sampling.random_seed is rejected.
    with pytest.raises(ConfigurationError, match="loop.run_seed"):
        normalize_config({"sampling": {"random_seed": 7}})

    # OQ-1: held-out eval retries once in-stream, then raises in _finish() once retries exhaust.
    run = object.__new__(_Run)
    run.root = "snap-seed"
    run.val_tasks = ("v1",)
    run.metric = "correct"
    run.options = {"held_out_top_k": 3, "held_out_episodes": 1, "held_out_training_weight": 0.25}
    run.tree = SearchTree(("t1",))
    run.tree.plant_seed("snap-seed", {"t1": _obs(0)})
    recorded: dict = {}
    stop_state = {"reason": None}
    run.runtime = SimpleNamespace(
        stop_reason=lambda: stop_state["reason"],
        record=lambda k, v: recorded.__setitem__(k, v),
        finish_selected=lambda reason, retained, selected, selected_evaluation=None: dict(
            reason=reason, selected=selected
        ),
    )
    run.state = {
        "phase": "held_out",
        "work": {},
        "placements": {},
        "held_out": {},
        "held_out_eval_ids": {},
        "held_out_failures": [],
        "held_out_retries": {},
    }
    retry_reqs = run._held_out_done(SimpleNamespace(key="held-out:seed:1", failed=True, value=None, error="boom"), SEED)
    assert len(retry_reqs) == 1 and retry_reqs[0]["key"] == "held-out:seed:1:r1"
    assert run.state["held_out_failures"] == []
    # Exhaust retries -> recorded into held_out_failures and raises in _finish().
    retry_reqs_2 = run._held_out_done(
        SimpleNamespace(key="held-out:seed:1:r1", failed=True, value=None, error="boom2"), SEED
    )
    assert retry_reqs_2 == []
    with pytest.raises(RuntimeError, match="held-out check lost"):
        run._finish()

    # Budget stop with incomplete/skipped held-out must record status="incomplete_held_out", NOT "completed".
    stop_state["reason"] = "budget_exhausted"
    run._finish()
    assert recorded["wallace:selection"]["status"] == "incomplete_held_out"

    run.state["held_out_failures"] = []
    run.state["phase"] = "train"
    run._finish()
    assert recorded["wallace:selection"]["status"] == "incomplete_held_out"

    # W-016 residue: wallace:selection records "completed" when all entrants have all held_out_episodes
    # with measured verdicts, "incomplete_held_out" when only receipts exist without measured verdicts,
    # and "no_held_out_tasks" when val is empty.
    stop_state["reason"] = None
    run.state["phase"] = "held_out"
    run.state["held_out_eval_ids"] = {SEED: ["val-1"]}
    run.state["held_out"] = {}
    run._finish()
    assert recorded["wallace:selection"]["status"] == "incomplete_held_out"

    run.state["held_out"] = {SEED: {"v1": [True]}}
    run._finish()
    assert recorded["wallace:selection"]["status"] == "completed"

    run.val_tasks = ()
    run.state["phase"] = "train"
    run._finish()
    assert recorded["wallace:selection"]["status"] == "no_held_out_tasks"


def test_audit_control_flow_selection_repetitions_and_blank_root_pass():
    from types import SimpleNamespace

    from corsi.algorithm.wallace.orchestrator import _Run

    # 1. evaluation.repetitions != 1 is rejected at prepare() time.
    tasks = [SimpleNamespace(split="train", task_id="t1")]
    with pytest.raises(ValueError, match="repetitions"):
        prepare({}, tasks=tasks, evaluation_options={"repetitions": 2})
    prepare({}, tasks=tasks, evaluation_options={"repetitions": 1})

    # 2. Concurrency > 1 passes validate_loop with matching scheduling quotas.
    cfg_multi = normalize_config({"proposal_concurrency": 2, "window_size": 2})
    validate_loop(cfg_multi, {"scheduling": {"quotas": {"search": {"frontier": 2}, "compute": {"slots": 2}}}})

    # 3. Blank-root gate PASS branch: climbs to BLANK_ROOT with net_passes >= threshold -> live!
    tree = SearchTree(
        ("t1", "t2", "t3"),
        gap=GapRules(task_episodes=4),
        placement=PlacementRules(require_gain=False, blank_root_net_passes=1),
    )
    tree.plant_seed("s0", {"t1": _obs(4), "t2": _obs(0), "t3": _obs(0)})
    draw = tree.draw()
    outcome = tree.place(
        draw.number,
        draw_node_id(draw.number),
        "s1",
        {"t1": _obs(0), "t2": _obs(4), "t3": _obs(4)},
    )
    assert outcome.climbed is True
    assert outcome.node.placed_under == BLANK_ROOT
    assert outcome.node.dead is False

    # 4. Contender with zero held-out evidence cannot beat seed when seed has held-out evidence.
    seed_node = tree.node(SEED)
    cand_node = outcome.node
    ranked = rank_finalists(
        seed_node,
        [cand_node],
        {SEED: {"v1": Tally(measured=2, passes=1)}},
        training_weight=0.25,
    )
    assert ranked[0].node_id == SEED

    # 5. _should_start_held_out skips held-out phase if runtime.stop_reason() is set,
    #    and _held_out_done counts failure-scored items as False.
    run = object.__new__(_Run)
    run.state = {"phase": "train", "work": {}, "held_out": {}, "held_out_eval_ids": {}}
    run.val_tasks = ("v1",)
    run.metric = "correct"
    run.tree = tree
    run.runtime = SimpleNamespace(stop_reason=lambda: "budget_exhausted")
    assert run._should_start_held_out([]) is False
    run.runtime = SimpleNamespace(stop_reason=lambda: None)
    assert run._should_start_held_out([]) is True

    fake_res = SimpleNamespace(
        failed=False,
        value={
            "evaluation_id": "val-1",
            "complete": True,
            "conditions": {
                "metrics": {"correct": {"direction": "maximize"}},
                "require_all_attempted": True,
            },
            "items": [{"task_id": "v1", "status": "error", "score_source": "failure", "scores": {"correct": 0}}],
        },
    )
    run._held_out_done(fake_res, SEED)
    assert run.state["held_out"][SEED]["v1"] == [False]


def test_orchestrator_verdict_error_branches() -> None:
    from types import SimpleNamespace

    from corsi.algorithm.wallace.orchestrator import _Run
    from corsi.contracts.validation import InvalidEvaluationResult

    run = object.__new__(_Run)
    run.metric = "resolved"
    run.search = SimpleNamespace(managed_key=lambda key: f"managed:{key}")

    def _res(value):
        return SimpleNamespace(key="ep-1", value=value)

    # 1. Missing or mismatched evaluation_id.
    with pytest.raises(InvalidEvaluationResult, match="managed report"):
        run._verdict(_res(None), "t1")
    with pytest.raises(InvalidEvaluationResult, match="managed report"):
        run._verdict(_res({"evaluation_id": "other"}), "t1")

    # 2. Non-maximize metric direction.
    with pytest.raises(InvalidEvaluationResult, match="maximized"):
        run._verdict(
            _res(
                {
                    "evaluation_id": "managed:ep-1",
                    "conditions": {"metrics": {"resolved": {"direction": "minimize"}}},
                    "items": [],
                }
            ),
            "t1",
        )

    # 3. Mismatched task_id.
    with pytest.raises(InvalidEvaluationResult, match="different task"):
        run._verdict(
            _res(
                {
                    "evaluation_id": "managed:ep-1",
                    "conditions": {"metrics": {"resolved": {"direction": "maximize"}}},
                    "complete": True,
                    "items": [{"task_id": "t2", "status": "graded", "scores": {"resolved": 1}}],
                }
            ),
            "t1",
        )

    # 4. Non-binary score.
    with pytest.raises(InvalidEvaluationResult, match="binary"):
        run._verdict(
            _res(
                {
                    "evaluation_id": "managed:ep-1",
                    "conditions": {"metrics": {"resolved": {"direction": "maximize"}}},
                    "complete": True,
                    "items": [{"task_id": "t1", "status": "graded", "scores": {"resolved": 0.5}}],
                }
            ),
            "t1",
        )

    # 5. Incomplete / ungraded item returns (None, None); valid binary item returns (eval_id, bool).
    assert run._verdict(
        _res(
            {
                "evaluation_id": "managed:ep-1",
                "conditions": {"metrics": {"resolved": {"direction": "maximize"}}},
                "complete": False,
                "items": [{"task_id": "t1", "status": "graded", "scores": {"resolved": 1}}],
            }
        ),
        "t1",
    ) == (None, None)
    assert run._verdict(
        _res(
            {
                "evaluation_id": "managed:ep-1",
                "conditions": {"metrics": {"resolved": {"direction": "maximize"}}},
                "complete": True,
                "items": [{"task_id": "t1", "status": "graded", "scores": {"resolved": 1}}],
            }
        ),
        "t1",
    ) == ("managed:ep-1", True)


def test_plan_experiment_wallace_binds_tool_calling_agent_core_client(tmp_path, monkeypatch):
    import asyncio

    import openjiuwen.core.foundation.llm as llm
    import yaml

    from corsi.application.experiment import plan_experiment
    from corsi.kernel.recipe import load_recipe
    from corsi.substrate.metering.model_client import AgentCoreClient
    from tests.support.paths import PROJECT

    monkeypatch.setenv("OPENAI_API_KEY", "secret-must-not-leak")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://provider.invalid/v1")
    monkeypatch.setenv("WORKER_MODEL_NAME", "wallace-worker-model")

    path = Path(PROJECT) / "examples/searchqa/variants/liteagent-searchqa-wallace.yaml"
    planned = plan_experiment(path, tmp_path / "run")
    recipe = planned["recipe"]
    worker_client = recipe["worker"]["client"]
    assert worker_client["module"] == "corsi.substrate.metering.model_client"
    assert worker_client["name"] == "AgentCoreClient"
    cfg = worker_client["config"]
    assert cfg["api_key_env"] == "OPENAI_API_KEY"
    assert cfg["api_base_env"] == "OPENAI_BASE_URL"
    assert cfg["model_env"] == "WORKER_MODEL_NAME"
    assert cfg["max_tokens"] is None
    assert "model" not in cfg and "api_base" not in cfg
    frozen_yaml = yaml.safe_dump(recipe)
    assert "secret-must-not-leak" not in frozen_yaml
    assert "provider.invalid" not in frozen_yaml
    assert "wallace-worker-model" not in frozen_yaml

    (tmp_path / "source").mkdir()
    recipe_path = tmp_path / "recipe.yaml"
    recipe_path.write_text(frozen_yaml, encoding="utf-8")
    resolved = load_recipe(recipe_path)
    resolved_cfg = resolved.config["worker"]["client"]["config"]

    captured = {}

    class _FakeModel:
        def __init__(self, client_cfg, request_cfg):
            captured["client_cfg"] = client_cfg
            captured["request_cfg"] = request_cfg

        async def invoke(self, **kwargs):
            captured["invoke"] = kwargs
            return "ok"

    monkeypatch.setattr(llm, "Model", _FakeModel)
    client = AgentCoreClient(**resolved_cfg)
    assert client.model_name == "wallace-worker-model"
    assert captured["client_cfg"].api_base == "https://provider.invalid/v1"
    tools = [{"type": "function", "function": {"name": "write_draft", "parameters": {"type": "object"}}}]
    result = asyncio.run(
        client.invoke(
            messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "edit"}],
            tools=tools,
        )
    )
    assert result == "ok"
    assert captured["invoke"]["tools"] == tools

    # Wrapping AgentCoreClient in a MeteredModel/BoundModel with placeholder model_name
    # must resolve the real env model ID and never send "environment-selected-agent".
    from types import SimpleNamespace

    from corsi.algorithm.wallace.proposer.model_bridge import BoundOpenJiuwenModel

    metered_like = SimpleNamespace(client=client, model_name="environment-selected-agent", invoke=client.invoke)
    bound_like = SimpleNamespace(_model=metered_like, invoke=client.invoke)
    oj_model = BoundOpenJiuwenModel(bound_like)
    assert oj_model.model_config.model_name == "wallace-worker-model"
    captured.pop("invoke", None)
    asyncio.run(oj_model.invoke([{"role": "user", "content": "hi"}], model="environment-selected-agent", tools=tools))
    assert captured["invoke"].get("model") != "environment-selected-agent"
    assert captured["invoke"]["tools"] == tools


def test_wrs_sampling_lineage_error_handling_and_orchestrator_digester_queue():
    from types import SimpleNamespace

    from corsi.algorithm.wallace.lineage import read_edits, read_notes
    from corsi.algorithm.wallace.orchestrator import _digest_key, _Run
    from corsi.algorithm.wallace.sampling import NodeStanding, priorities
    from corsi.contracts.validation import InvalidOperatorOutput
    from corsi.substrate.metering.llm_meter import BudgetExhausted

    # 1. WRS priorities favor higher pass_rate/unique (when promise > 0) and penalize children/failures/climbs.
    standings = [
        NodeStanding(
            "seed",
            pass_rate=0.25,
            unique=0.0,
            climbed=False,
            live_children=1,
            in_progress=0,
            derived_depth=1,
            failed_draws=0,
        ),
        NodeStanding(
            "n1",
            pass_rate=0.75,
            unique=0.5,
            climbed=False,
            live_children=0,
            in_progress=0,
            derived_depth=2,
            failed_draws=0,
        ),
        NodeStanding(
            "n_climbed",
            pass_rate=0.75,
            unique=0.5,
            climbed=True,
            live_children=0,
            in_progress=0,
            derived_depth=2,
            failed_draws=4,
        ),
    ]
    weights = priorities(standings, seed_pass_rate=0.25, rules=SamplingRules(promise=1.0))
    assert weights["n1"] > weights["seed"]
    assert weights["n1"] > weights["n_climbed"]

    tasks = ("t1", "t2")
    tree = SearchTree(tasks)
    tree.plant_seed("s0", {"t1": _obs(0), "t2": _obs(0)})
    d1 = tree.draw()
    tree.place(d1.number, draw_node_id(d1.number), "s1", {"t1": _obs(4), "t2": _obs(4)})

    # 2. read_notes / read_edits survive InvalidOperatorOutput cleanly (F-08).
    class _BrokenArtifactRuntime:
        def artifact(self, key, name, max_bytes=None):
            raise InvalidOperatorOutput("missing artifact")

    assert read_notes(_BrokenArtifactRuntime(), "opt-1") == {"hypothesis": "", "explanation": ""}
    assert read_edits(_BrokenArtifactRuntime(), "opt-1") == []

    # 3. Orchestrator prioritized digest_queue + global digester_concurrency cap + retry re-queue (D-10).
    run = object.__new__(_Run)
    run.tree = tree
    run.tasks = tasks
    run.metric = "score"
    run.options = {"digester_concurrency": 2, "proposal_concurrency": 1, "window_size": 1, "stall_draw_limit": 0}
    run.state = {
        "phase": "train",
        "work": {},
        "batches": {},
        "attempts": {"attempt-0001": {"parent": SEED, "waiting_digest": True}},
        "placements": {},
        "digested": [],
        "digest_queue": [
            {
                "key": _digest_key("n_bg", "t1", ""),
                "node_id": "n_bg",
                "task_id": "t1",
                "passed_episode": "",
                "eval_id": "e:0",
                "priority": 1,
            },
            {
                "key": _digest_key(SEED, "t1", ""),
                "node_id": SEED,
                "task_id": "t1",
                "passed_episode": "",
                "eval_id": "e:0",
                "priority": 0,
            },
            {
                "key": _digest_key(SEED, "t2", ""),
                "node_id": SEED,
                "task_id": "t2",
                "passed_episode": "",
                "eval_id": "e:1",
                "priority": 0,
            },
        ],
        "digest_in_flight": {},
        "digest_retries": {},
        "digest_records": {},
        "digest_seq": 0,
        "wrapper": {"prefix": [], "suffix": []},
    }
    run.runtime = SimpleNamespace(
        stop_reason=lambda: None,
        view=lambda sid: SimpleNamespace(snapshot_id=sid, files={"prompts/system.md": b"sys"}),
        evaluation_report=lambda eid: {
            "evaluation_id": eid,
            "split": "train",
            "complete": True,
            "items": [
                {"task_id": "t1", "status": "graded", "scores": {"score": 0}, "calls": []},
                {"task_id": "t2", "status": "graded", "scores": {"score": 0}, "calls": []},
            ],
        },
        artifact=lambda *a, **kw: None,
    )

    reqs = run._dispatch_digests()
    assert len(reqs) == 1
    assert reqs[0]["kind"] == "compute"
    assert reqs[0]["slot"] == "diagnose"
    batch = reqs[0]["request"].stage_notes["wallace_digest_batch"]
    # Global cap of 2 respected, and priority 0 (draw_digests) preempts priority 1 (background).
    assert len(batch) == 2
    assert all(entry["node_id"] == SEED for entry in batch)
    assert len(run.state["digest_queue"]) == 1
    # Calling again while 2 slots are in flight dispatches nothing.
    assert run._dispatch_digests() == []

    # Simulate partial completion: t1 succeeds, t2 fails -> t2 re-queued for retry, t1 marked digested.
    dkey = reqs[0]["key"]
    fake_diag = SimpleNamespace(
        key=dkey,
        failed=False,
        value=SimpleNamespace(
            plan='{"succeeded": [{"node_id": "seed", "task_id": "t1", "passed_episode": ""}], '
            '"failed": [{"node_id": "seed", "task_id": "t2", "passed_episode": ""}]}'
        ),
    )
    run._diagnose_done(fake_diag)
    assert _digest_key(SEED, "t1", "") in run.state["digested"]
    assert _digest_key(SEED, "t2", "") not in run.state["digested"]
    assert run.state["digest_retries"].get(_digest_key(SEED, "t2", "")) == 1
    assert any(item["task_id"] == "t2" for item in run.state["digest_queue"])

    # 4. BudgetExhausted during run() is caught and routes cleanly to _finish() (F-10).
    finished = {"called": False}

    class _ExhaustedSearch:
        pending = True

        def wait_completed(self):
            raise BudgetExhausted("done")

    run.search = _ExhaustedSearch()
    run.runtime = SimpleNamespace(
        stop_reason=lambda: None,
        root_snapshot_id="s0",
    )
    run.state["phase"] = "train"
    run._finish = lambda: finished.__setitem__("called", True) or "s0"
    assert run.run() == "s0"
    assert finished["called"] is True

    # 5. Immediate commit_candidate_decision at _settle() (F-11) & discard open draw on missing evidence (F-12).
    committed_decisions = []
    run.state["batches"] = {
        SEED: {
            "snapshot": "s0",
            "tasks": {
                "t1": {"episodes": [(1, "e-s1", True)], "inherit": False},
                "t2": {"episodes": [(1, "e-s2", False)], "inherit": False},
            },
        }
    }
    run.state["attempts"] = {}
    run.state["placements"] = {}
    run.tree = SearchTree(tasks)
    run.runtime = SimpleNamespace(
        max_attempts=10,
        stop_reason=lambda: None,
        commit_candidate_decision=lambda *a, **kw: committed_decisions.append((a, kw)),
        commit_round=lambda *a, **kw: None,
        record=lambda *a, **kw: None,
        evaluation_report=lambda eid: {"evaluation_id": eid, "split": "train", "complete": True, "items": []},
        view=lambda sid: SimpleNamespace(files={}),
    )
    run._settle(SEED)
    assert run.tree.node(SEED) is not None
    # Draw and place a child to verify commit_candidate_decision is called right at _settle().
    child_draw = run.tree.draw()
    child_id = draw_node_id(child_draw.number)
    run.state["attempts"][child_id] = {"draw": child_draw.number, "base": SEED, "focus": list(child_draw.focus_tasks)}
    run.state["batches"][child_id] = {
        "snapshot": "s-child",
        "tasks": {
            "t1": {"episodes": [(1, "e-c1", True)], "inherit": False},
            "t2": {"episodes": [(1, "e-c2", True)], "inherit": False},
        },
    }
    run._settle(child_id)
    assert len(committed_decisions) == 1
    assert committed_decisions[0][0][0] == child_id

    # Parent missing evidence must discard its open draw instead of leaking it (F-12).
    for node in run.tree.nodes:
        object.__setattr__(node, "evidence", {})
    run.state["work"] = {}
    run.state["digest_queue"] = []
    run.state["digest_in_flight"] = {}
    run.state["digest_records"] = {}
    run.state["attempts"] = {}
    run.state["placements"] = {}
    run.state["batches"] = {}
    run.state["episodes"] = 0
    run.options["episode_budget"] = 0
    before_open = len(run.tree.open_draws)
    assert run._refill() == []
    assert len(run.tree.open_draws) == before_open


def test_batch2_measurement_inconclusive_config_path_db_pin_and_checkpoint_coverage(monkeypatch):
    from types import SimpleNamespace

    from corsi.algorithm.wallace.checkpoint import CHECKPOINT
    from corsi.algorithm.wallace.measurement import triage_keeps
    from corsi.algorithm.wallace.operators.optimize.wallace_proposer import _cfg_int
    from corsi.algorithm.wallace.orchestrator import _digest_key, _Run
    from corsi.substrate.configuration import ConfigurationError
    from corsi.substrate.metering.model_client import AgentCoreClient

    # Parity with agent-core 9fae32b56: GapRules.verdict treats unmeasured (measured == 0) as Tally(task_episodes, 0).
    gap = GapRules(task_episodes=4)
    assert gap.verdict(Tally(0, 0), Tally(4, 4)) == "gained"
    assert gap.verdict(Tally(4, 4), Tally(0, 0)) == "lost"
    assert gap.verdict(Tally(4, 0), Tally(4, 2)) == "gained"

    # W-056: triage_keeps refuses to inherit when parent.measured == 0.
    assert triage_keeps(Tally(0, 0), 0, 1, gap) is False
    assert triage_keeps(Tally(4, 0), 0, 1, gap) is True

    # W-089: normalize_config emits bare field names (assembly.py prefixes orchestrator.config.).
    with pytest.raises(ConfigurationError) as exc_info:
        normalize_config({"window_size": 0})
    assert exc_info.value.path == "window_size"

    # W-040: direct tree.place() places an all-inconclusive candidate dead under BLANK_ROOT and penalizes
    # parent WRS priority via failed_draws; orchestrator._settle() rejects before placement (no dead node).
    tasks = ("t1", "t2")
    tree = SearchTree(tasks)
    tree.plant_seed("s0", {"t1": _obs(0), "t2": _obs(0)})
    prio_before = tree.priorities()[SEED]
    d1 = tree.draw()
    n1_id = draw_node_id(d1.number)
    outcome = tree.place(
        d1.number, n1_id, "s1", {"t1": Observation(Tally(0, 0), ()), "t2": Observation(Tally(0, 0), ())}
    )
    assert outcome.node.dead is True
    assert outcome.node.placed_under == BLANK_ROOT
    assert outcome.node.derived_from == SEED
    assert tree.priorities()[SEED] < prio_before

    # Verify orchestrator._settle routes all-inconclusive candidate to finish_attempt (never empty commit_candidate_decision).
    finished_attempts = []
    committed_decisions = []
    run = object.__new__(_Run)
    run.tree = SearchTree(tasks)
    run.tree.plant_seed("s0", {"t1": _obs(0), "t2": _obs(0)})
    d2 = run.tree.draw()
    n2_id = draw_node_id(d2.number)
    run.tasks = tasks
    run.metric = "score"
    run.options = {"digester_concurrency": 4, "proposal_concurrency": 1, "window_size": 1, "stall_draw_limit": 0}
    run.state = {
        "phase": "train",
        "work": {},
        "batches": {
            n2_id: {
                "snapshot": "s-inconc",
                "tasks": {
                    "t1": {"episodes": [(1, None, None)], "inherit": False},
                    "t2": {"episodes": [(1, None, None)], "inherit": False},
                },
            }
        },
        "attempts": {n2_id: {"draw": d2.number, "base": SEED, "focus": list(d2.focus_tasks)}},
        "placements": {},
        "stalled": 0,
        "digested": [],
        "digest_queue": [],
        "digest_in_flight": {},
        "digest_retries": {},
        "digest_records": {},
        "digest_seq": 0,
        "wrapper": {"prefix": [], "suffix": []},
    }
    run.runtime = SimpleNamespace(
        max_attempts=10,
        stop_reason=lambda: None,
        commit_candidate_decision=lambda *a, **kw: committed_decisions.append((a, kw)),
        finish_attempt=lambda *a, **kw: finished_attempts.append((a, kw)),
        commit_round=lambda *a, **kw: None,
        record=lambda *a, **kw: None,
        evaluation_report=lambda eid: {"evaluation_id": eid, "split": "train", "complete": True, "items": []},
        view=lambda sid: SimpleNamespace(snapshot_id=sid, files={}),
    )
    run._settle(n2_id)
    assert committed_decisions == []
    assert len(finished_attempts) == 1
    assert finished_attempts[0][0][:3] == (n2_id, "failed", "no_measured_episodes")
    assert run.tree.node(n2_id) is None
    standings, _, _ = run.tree.standings()
    assert standings[0].failed_draws == 0

    # Dispatch does not leak host db_dir or db_path and passes concurrency via ctx.inputs.
    run.state["digest_queue"] = [
        {
            "key": _digest_key(SEED, "t1", ""),
            "node_id": SEED,
            "task_id": "t1",
            "passed_episode": "",
            "eval_id": "e:0",
            "priority": 0,
        }
    ]
    run.runtime.evaluation_report = lambda eid: {
        "evaluation_id": eid,
        "split": "train",
        "complete": True,
        "items": [{"task_id": "t1", "status": "graded", "scores": {"score": 0}, "calls": []}],
    }
    reqs = run._dispatch_digests()
    assert len(reqs) == 1
    stage_notes = reqs[0]["request"].stage_notes
    assert "wallace_db_dir" not in stage_notes
    assert "wallace_batch_file" not in stage_notes

    # Persistent diagnose failure tracks failure count and unblocks waiting draws with no required digests.
    dkey = reqs[0]["key"]
    run._diagnose_done(SimpleNamespace(key=dkey, failed=True, value=None))
    run._diagnose_done(SimpleNamespace(key="sync-2", failed=True, value=None))
    assert run.state["digest_sync_failures"] == 2
    assert run._draw_digests_ready({"required_digests": []}) is True

    # WallaceCheckpoint collects in-flight batch receipts and queued digest eval_ids.
    saved = CHECKPOINT.dump(
        {
            "tree": {"nodes": {"seed": {"snapshot_id": "s0", "evidence": {}}}},
            "batches": {
                "attempt-00000001": {
                    "snapshot": "s1",
                    "tasks": {"t1": {"episodes": [[1, "eval-batch-1", True]]}},
                }
            },
            "digest_queue": [{"eval_id": "eval-q-1"}],
        }
    )
    assert "s0" in saved.snapshots and "s1" in saved.snapshots
    assert "eval-batch-1" in saved.evaluations and "eval-q-1" in saved.evaluations

    # Zero-valued proposer integer knobs stay 0 instead of falling back via `or`.
    assert _cfg_int({"max_research_calls": 0, "research_warning_turns": 0}, "max_research_calls", 12) == 0
    assert _cfg_int({"max_research_calls": 0, "research_warning_turns": 0}, "research_warning_turns", 3) == 0
    assert _cfg_int({}, "max_research_calls", 12) == 12

    # W-087: AgentCoreClient forwards reasoning & context_window & max_tokens=None into ModelRequestConfig.
    captured_req = {}

    class _FakeModel:
        def __init__(self, model_client_config, model_config):
            captured_req["model_config"] = model_config

    monkeypatch.setenv("WALLACE_TEST_KEY", "sk-test")
    monkeypatch.setattr("openjiuwen.core.foundation.llm.Model", _FakeModel)
    AgentCoreClient(
        client_provider="OpenAI",
        api_key_env="WALLACE_TEST_KEY",
        model="fake-model",
        api_base="http://localhost:1/v1",
        max_tokens=None,
        reasoning={"effort": "high"},
        context_window=131_072,
    )
    reasoning_cfg = getattr(captured_req["model_config"], "reasoning", None)
    assert reasoning_cfg is not None and getattr(reasoning_cfg, "effort", None) == "high"
    assert getattr(captured_req["model_config"], "context_window", None) == 131_072
    assert getattr(captured_req["model_config"], "max_tokens", "set") is None


def test_d15_named_worker_models_and_run_seed_inheritance(tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace

    from openjiuwen.core.foundation.llm import AssistantMessage, ToolCall, UsageMetadata

    from corsi.algorithm.wallace.operators.diagnose.wallace_digester import WallaceDigester
    from corsi.algorithm.wallace.operators.optimize.wallace_proposer import (
        WallaceAgentProposer,
        _shuffle_focus_tasks,
    )
    from corsi.application.harness import _recipe, _worker_named_models
    from corsi.contracts.interfaces import CandidateWorkspace
    from corsi.contracts.models import DiagnoseInput, EditTask, OperatorContext
    from corsi.harness.registry import harness as get_harness
    from corsi.kernel.dispatch.worker_model import build_models
    from corsi.kernel.recipe import normalize_recipe

    # 1. _worker_named_models, _recipe model_name propagation, and normalize_recipe accept worker.models
    named_cfg = _worker_named_models(
        {
            "models": {
                "research": {"model_env": "RESEARCH_MODEL", "max_tokens": None},
                "digester": {"model_env": "DIGEST_MODEL", "reasoning_effort": "low"},
            }
        }
    )
    assert set(named_cfg) == {"digester", "research"}
    assert named_cfg["research"]["model_env"] == "RESEARCH_MODEL"
    assert named_cfg["digester"]["reasoning"] == {"effort": "low"}

    with pytest.raises(ValueError, match="lowercase letters"):
        _worker_named_models({"models": {"BadName": {"model_env": "X"}}})

    (tmp_path / "source").mkdir()
    selected = get_harness("liteagent")
    native = {"source_dir": str(tmp_path), "python_executable": "python"}
    wallace_profile = {
        "runtime": {"prompt_profile": "qa_skill_v1"},
        "resources": "text",
        "scope": {"editable": ["prompt"], "readonly": []},
        "loop": {"max_attempts": 1, "stage_timeout": 60, "max_retries": 0},
        "evaluation": {"repetitions": 1},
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
            "model": "gpt-5",
            "models": {"research": {"model": "gpt-5-mini", "max_tokens": None}},
        },
    }
    built = _recipe(
        "liteagent",
        selected,
        native,
        wallace_profile,
        {"benchmark": {"module": "corsi.adapters.benchmark.searchqa", "name": "SearchQABenchmark", "config": {}}},
    )
    assert built["worker"]["model_name"] == "gpt-5"
    assert built["worker"]["client"]["config"]["model"] == "gpt-5"
    assert built["worker"]["models"]["research"]["model_name"] == "gpt-5-mini"
    assert built["worker"]["models"]["research"]["client"]["config"]["model"] == "gpt-5-mini"
    built["target"]["source"] = "source"
    normalized_built = normalize_recipe(built, components=False, base_dir=tmp_path)
    assert normalized_built.config["worker"]["model_name"] == "gpt-5"
    assert normalized_built.config["worker"]["models"]["research"]["model_name"] == "gpt-5-mini"
    minimal_recipe = {
        "name": "wallace-named-models-test",
        "target": {
            "source": "source",
            "include": ["**"],
            "exclude": [],
            "adapter": {"module": "corsi.adapters.target.local", "name": "LocalTarget", "config": {}},
        },
        "scope": {"editable": ["prompts/**"], "readonly": ["agent.yaml"], "no_access": []},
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
                    "provider": "openai-compatible",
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
    resolved = normalize_recipe(minimal_recipe, components=False, base_dir=tmp_path)
    assert "research" in resolved.config["worker"]["models"]

    # 2. build_models shares one UsageMeter across primary + named models and rejects external agent workers
    created_clients = []

    class _FakeMeterClient:
        metering = "external"

        def __init__(self, tag="main"):
            self.tag = tag
            self.model_name = f"model-{tag}"

    def _fake_construct(ref):
        client = _FakeMeterClient(tag=ref.get("tag", "main"))
        created_clients.append(client)
        return client

    monkeypatch.setattr("corsi.kernel.dispatch.worker_model.construct", _fake_construct)
    worker_dir = tmp_path / "exec"
    worker_dir.mkdir()
    primary, named = build_models(
        worker_dir,
        {
            "model": {
                "provider": "openai-compatible",
                "model_name": "main-model",
                "client": {"tag": "main"},
                "models": {
                    "research": {
                        "provider": "openai-compatible",
                        "model_name": "res-model",
                        "client": {"tag": "research"},
                    }
                },
            },
            "meter": {},
            "facts": [],
            "context": {"run_id": "run-1", "purpose": "worker_usage", "stage": "optimize", "attempt_id": "a1"},
        },
    )
    assert primary is not None
    assert "research" in named
    assert named["research"]._model.meter is primary._model.meter

    # 3. WallaceDigester prefers ctx.models["digester"] over ctx.model
    used_models = []

    class _TagModel:
        def __init__(self, tag: str):
            self.model_name = tag

        async def invoke(self, **kwargs):
            _ = kwargs
            used_models.append(self.model_name)
            return AssistantMessage(
                content=json.dumps({"cuts": []}) if len(used_models) == 1 else "⟦Task⟧ ok\n⟦Judge⟧ Failed.",
                usage_metadata=UsageMetadata(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            )

    digester = WallaceDigester(layout="liteagent", digester_concurrency=1)
    item = {
        "task_id": "t1",
        "status": "graded",
        "scores": {"correct": 0},
        "calls": [
            {
                "stage": "execute",
                "result": {
                    "output": {
                        "trace": [
                            {
                                "type": "message",
                                "message": {
                                    "role": "assistant",
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "c1",
                                            "type": "function",
                                            "function": {"name": "read_skill", "arguments": '{"skill":"main"}'},
                                        }
                                    ],
                                },
                            },
                            {"type": "message", "message": {"role": "tool", "tool_call_id": "c1", "content": "guide"}},
                        ],
                        "answer": "wrong",
                    }
                },
            }
        ],
    }
    diag_ctx = OperatorContext(
        call_id="diag-1",
        config={"component_state_dir": str(tmp_path / "diag_state")},
        llm=_TagModel("main-model"),
        models={"digester": _TagModel("digester-model")},
    )
    digester.run(
        DiagnoseInput(
            parent=SimpleNamespace(snapshot_id="s0"),
            rollout={"snapshot_id": "s0"},
            stage_notes={
                "wallace_digest_batch": [{"node_id": "seed", "task_id": "t1", "passed_episode": "", "item": item}],
                "wallace_primary_metric": "correct",
            },
        ),
        diag_ctx,
    )
    assert used_models and all(name == "digester-model" for name in used_models)

    # 4. WallaceAgentProposer routes ResearchSubagent through ctx.models["research"] and inherits wallace_run_seed
    role_calls = {"main": 0, "research": 0}
    seen_main_sys: list[str] = []

    class _RoleModel:
        def __init__(self, role: str):
            self.model_name = f"{role}-model"
            self.role = role

        async def invoke(self, **kwargs):
            role_calls[self.role] += 1
            msgs = kwargs.get("messages") or []
            sys_msg = str(
                getattr(msgs[0], "content", None) or (msgs[0].get("content") if isinstance(msgs[0], dict) else "")
            )
            if '"claims"' in sys_msg:
                return AssistantMessage(content=json.dumps({"claims": ["C1"]}))
            if self.role == "research":
                return AssistantMessage(content="Research report.")
            seen_main_sys.append(sys_msg)
            if role_calls["main"] == 2:
                return AssistantMessage(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="tc1",
                            type="function",
                            name="task_tool",
                            arguments=json.dumps({"subagent_type": "task_researcher", "task_description": "check"}),
                        )
                    ],
                )
            return AssistantMessage(content="No edits.")

    class _RoWs(CandidateWorkspace):
        parent_id = "s0"

        def __init__(self):
            self._files = {"agent.yaml": b"prompts:\n  system: prompts/system.md\n", "prompts/system.md": b"sys\n"}

        def list_paths(self):
            return list(self._files)

        def read_bytes(self, path):
            return self._files[path]

        def write_bytes(self, path, content):
            self._files[path] = content

        def delete(self, path):
            self._files.pop(path, None)

        def access(self, path):
            return "editable"

    proposer = WallaceAgentProposer(layout="liteagent", max_iterations=4, warning_turns=1)
    assert proposer.cfg.get("random_seed") is None

    opt_ctx = OperatorContext(
        call_id="opt-1",
        config={"component_state_dir": str(tmp_path / "opt_state")},
        llm=_RoleModel("main"),
        models={"research": _RoleModel("research")},
    )
    proposer.edit(
        _RoWs(),
        EditTask(
            instruction="s",
            stage_notes={
                "wallace_candidate_id": "attempt-00000001",
                "wallace_parent_node_id": "seed",
                "wallace_focus_tasks": ["t1", "t2", "t3", "t4"],
                "wallace_run_seed": 77,
                "wallace_parent_results": {t: {"passes": 0, "episodes": 4} for t in ("t1", "t2", "t3", "t4")},
                "wallace_focus_digests": {"t1": "D1"},
            },
        ),
        opt_ctx,
    )
    assert role_calls["research"] == 1
    assert role_calls["main"] >= 2
    expected_focus = _shuffle_focus_tasks(["t1", "t2", "t3", "t4"], random_seed=77, candidate_id="attempt-00000001")
    assert expected_focus != ["t1", "t2", "t3", "t4"]
    assert f"Address the focus tasks in this order: {', '.join(expected_focus)}." in seen_main_sys[0]


def test_zero_measured_never_inherits_triage_or_enters_blank_root_live():
    step = measurement_step(
        GapRules(task_episodes=4, triage_tolerance=0.5),
        Tally(measured=0, passes=0, inconclusive=5),
        parent=Tally(measured=4, passes=1),
    )
    assert step.inherit is False

    tree = SearchTree(("t1",), gap=GapRules(task_episodes=4), placement=PlacementRules(blank_root_net_passes=0))
    tree.plant_seed("s0", {})
    tree.record_draw("seed", draw_number=1, priority=1.0)
    placement = tree.place(1, "c1", "s1", {})
    assert placement.node.placed_under == BLANK_ROOT
    assert placement.node.dead is True
    assert placement.reason == "blank_root_gate_no_measured_episodes"
