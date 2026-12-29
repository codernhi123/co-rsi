# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for Arbor config, IdeaTree, ConvergenceDetector, Coordinator, and example YAML."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from corsi.algorithm.arbor.config import normalize_config, prepare, validate_loop
from corsi.algorithm.arbor.convergence import ConvergenceConfig, ConvergenceDetector
from corsi.algorithm.arbor.idea_tree import IdeaNode, IdeaTree
from corsi.algorithm.arbor.operators.diagnose import (
    ArborDecider,
    ArborDistiller,
    ArborPlanner,
    ArborPropagator,
)
from corsi.algorithm.arbor.orchestrator import _apply_plan_to_tree, _format_diff_summary
from corsi.application.experiment import load_experiment
from corsi.contracts.models import DiagnoseInput, Insight, ScopeView

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Config, validate_loop, and prepare
# ---------------------------------------------------------------------------


def test_normalize_config_defaults_and_flat_tree_mode():
    cfg = normalize_config({})
    assert cfg["max_cycles"] == 20
    assert cfg["max_tree_depth"] == 2
    assert cfg["branching_factor"] == 3
    assert cfg["max_workers"] == 1
    assert cfg["merge_threshold"] == 0.05
    assert cfg["merge_threshold_mode"] == "absolute"
    assert cfg["skills_enabled"] is True
    assert cfg["enable_insight_propagation"] is True
    assert cfg["flat_tree_mode"] is False

    flat = normalize_config({"flat_tree_mode": True, "max_tree_depth": 4})
    assert flat["flat_tree_mode"] is True
    assert flat["max_tree_depth"] == 1

    unlimited = normalize_config({"max_tree_depth": None})
    assert unlimited["max_tree_depth"] is None


def test_normalize_config_rejects_invalid_values():
    with pytest.raises(ValueError, match="mapping"):
        normalize_config("bad")
    with pytest.raises(ValueError, match="merge_threshold_mode"):
        normalize_config({"merge_threshold_mode": "invalid"})
    with pytest.raises(ValueError, match="non-negative"):
        normalize_config({"merge_threshold": -0.1})
    with pytest.raises(ValueError, match="boolean"):
        normalize_config({"skills_enabled": "yes"})
    with pytest.raises(ValueError, match="convergence_warn_after"):
        normalize_config({"convergence_warn_after": 6, "convergence_force_after": 5})
    with pytest.raises(ValueError, match="convergence_force_after"):
        normalize_config({"convergence_force_after": 9, "convergence_stop_after": 8})


def test_validate_loop_scheduling_quota():
    validate_loop(normalize_config({"max_workers": 1}), {})
    cfg = normalize_config({"max_workers": 2})
    with pytest.raises(ValueError, match="loop.scheduling"):
        validate_loop(cfg, {"scheduling": {"quotas": {"search": {"frontier": 1}, "compute": {"slots": 2}}}})
    with pytest.raises(ValueError, match="loop.scheduling"):
        validate_loop(cfg, {"scheduling": {"quotas": {"search": {"frontier": 2}, "compute": {"slots": 1}}}})
    validate_loop(cfg, {"scheduling": {"quotas": {"search": {"frontier": 2}, "compute": {"slots": 2}}}})


def test_prepare_checks_splits_and_smoke_bounds():
    train = [SimpleNamespace(split="train", task_id=f"t{i}") for i in range(4)]
    val = [SimpleNamespace(split="val", task_id=f"v{i}") for i in range(2)]
    with pytest.raises(ValueError, match="train"):
        prepare({}, operators={}, tasks=val)
    with pytest.raises(ValueError, match="val"):
        prepare({}, operators={}, tasks=train)
    with pytest.raises(ValueError, match="smoke_eval_size"):
        prepare({"smoke_eval_size": 5}, operators={}, tasks=train + val)
    with pytest.raises(ValueError, match="smoke_min_non_empty"):
        prepare({"smoke_eval_size": 2, "smoke_min_non_empty": 3}, operators={}, tasks=train + val)
    prepared, identity, scores = prepare(
        {"smoke_eval_size": 2, "smoke_min_non_empty": 1}, operators={}, tasks=train + val
    )
    assert prepared["smoke_eval_size"] == 2
    assert identity["search"]["smoke_eval_size"] == 2
    assert scores is True


# ---------------------------------------------------------------------------
# IdeaTree
# ---------------------------------------------------------------------------


def _sample_tree(direction: str = "maximize", max_depth: int | None = 2) -> IdeaTree:
    root = IdeaNode(id="ROOT", parent_id=None, depth=0, hypothesis="Root objective", status="merged", score=0.5)
    return IdeaTree(
        root,
        max_depth=max_depth,
        meta={
            "baseline_score": 0.5,
            "trunk_score": 0.5,
            "val_baseline_score": 0.5,
            "val_trunk_score": 0.5,
            "metric_direction": direction,
        },
    )


def test_idea_tree_lifecycle_serialization_and_views():
    tree = _sample_tree(max_depth=2)
    d1 = tree.add_child("ROOT", "Direction 1: verification")
    assert d1.id == "1"
    assert d1.depth == 1
    l1 = tree.add_child("1", "Leaf 1.1: constraint check")
    l2 = tree.add_child("1", "Leaf 1.2: contradiction check")
    assert l1.id == "1.1"
    assert l2.id == "1.2"
    assert [n.id for n in tree.get_executable_pending_leaves()] == ["1.1", "1.2"]

    with pytest.raises(ValueError, match="max_depth"):
        tree.add_child("1.1", "Too deep")

    tree.update_node("ROOT", insight="Global prior: verification helps.")
    tree.update_node("1", insight="Direction 1 insight: fine-grained checks beat coarse prompts.")
    anc = tree.gather_ancestor_insights("1.1")
    assert anc.index("ROOT:") < anc.index("1:")

    tree.update_node("1.1", status="merged", score=0.75, test_score=0.72, insight="Merged 1.1 worked.")
    tree.update_node("1.2", status="done", score=0.40, insight="Hurt recall.")
    pruned = tree.prune_node("1.2", reason="Over-constrained answers.")
    assert pruned == ["1.2"]
    assert tree.get_node("1.2").status == "pruned"
    assert "[Pruned: Over-constrained answers.]" in tree.get_node("1.2").insight

    with pytest.raises(ValueError, match="merged"):
        tree.prune_node("1.1", reason="nope")
    with pytest.raises(ValueError, match="ROOT"):
        tree.prune_node("ROOT", reason="nope")

    assert tree.completed_cycles() == 2
    constraints = tree.get_constraints_block()
    assert "TREE SHAPE" in constraints
    assert "ROOT INSIGHT" in constraints
    assert "PRUNED LESSONS" in constraints
    assert "VALIDATED FINDINGS" in constraints

    compact = tree.to_compact_summary()
    assert "train_trunk=0.5000" in compact
    assert "1.1 [merged]" in compact
    assert "# Arbor Hypothesis Tree" in tree.to_markdown()
    assert "Node: 1.1" in tree.node_detail("1.1")

    restored = IdeaTree.from_dict(tree.to_dict())
    assert restored.to_dict() == tree.to_dict()


def test_idea_tree_threshold_and_direction_semantics():
    max_tree = _sample_tree(direction="maximize")
    assert max_tree.meets_merge_threshold(0.56, 0.50, threshold=0.05, mode="absolute") is True
    assert max_tree.meets_merge_threshold(0.54, 0.50, threshold=0.05, mode="absolute") is False
    assert max_tree.meets_merge_threshold(0.53, 0.50, threshold=0.05, mode="relative") is True
    assert max_tree.meets_merge_threshold(0.51, 0.50, threshold=0.05, mode="relative") is False
    assert max_tree.meets_merge_threshold(0.501, 0.50, threshold=0.0, mode="absolute") is True

    min_tree = _sample_tree(direction="minimize")
    assert min_tree.is_improvement(0.40, 0.50) is True
    assert min_tree.is_improvement(0.60, 0.50) is False
    assert min_tree.meets_merge_threshold(0.44, 0.50, threshold=0.05, mode="absolute") is True
    assert min_tree.meets_merge_threshold(0.46, 0.50, threshold=0.05, mode="absolute") is False


# ---------------------------------------------------------------------------
# ConvergenceDetector
# ---------------------------------------------------------------------------


def test_convergence_detector_escalation_parent_exhaustion_and_merge_reset():
    tree = _sample_tree(direction="maximize", max_depth=2)
    tree.add_child("ROOT", "Dir 1")
    cfg = ConvergenceConfig(
        enabled=True,
        min_experiments=3,
        window_size=4,
        improvement_threshold=0.01,
        parent_exhaustion_count=3,
        warn_after=2,
        force_after=3,
        stop_after=4,
    )
    detector = ConvergenceDetector(tree, cfg)

    # 3 non-improving experiments under parent "1"
    for idx, score in enumerate((0.48, 0.49, 0.50), 1):
        leaf = tree.add_child("1", f"Leaf {idx}")
        tree.update_node(leaf.id, status="done", score=score)
        sig = detector.on_experiment_complete(leaf.id)

    assert sig is not None
    assert sig.level == "paradigm_shift"
    assert sig.consecutive_non_improving == 3
    assert sig.exhausted_parents == ("1",)
    text = detector.format_intervention(sig)
    assert "PARADIGM SHIFT REQUIRED" in text
    assert "['1']" in text

    # 4th non-improving -> stop
    leaf4 = tree.add_child("1", "Leaf 4")
    tree.update_node(leaf4.id, status="done", score=0.45)
    sig4 = detector.on_experiment_complete(leaf4.id)
    assert sig4 is not None
    assert sig4.level == "stop"
    assert "override this recommendation ONLY" in detector.format_intervention(sig4)

    # Merged breakthrough resets consecutive stagnation count!
    tree.add_child("ROOT", "Dir 2")
    leaf5 = tree.add_child("2", "Breakthrough")
    tree.update_node(leaf5.id, status="merged", score=0.80)
    tree.meta["trunk_score"] = 0.80
    assert detector.on_experiment_complete(leaf5.id) is None

    # One non-improving trial after merge counts consecutive=1 (< warn_after=2), NOT 5!
    leaf6 = tree.add_child("2", "Post-merge miss")
    tree.update_node(leaf6.id, status="done", score=0.75)
    assert detector.on_experiment_complete(leaf6.id) is None


# ---------------------------------------------------------------------------
# Split Arbor operators (Planner, Distiller, Propagator, Decider)
# ---------------------------------------------------------------------------


def test_arbor_split_operators_and_retry_parsing():
    parent = ScopeView(snapshot_id="snap-root", files={"prompts/system.md": b"Solve carefully."})
    recorded = {}
    prompts_seen = []

    calls = iter(
        [
            "not valid json at all",
            json.dumps(
                {
                    "probe_block": {"first_principles": "Missing verification"},
                    "prune_nodes": [],
                    "add_nodes": [
                        {"temp_id": "d1", "parent_id": "ROOT", "hypothesis": "Verification direction"},
                        {
                            "temp_id": "l1",
                            "parent_id": "d1",
                            "mechanism": "Two-pass check",
                            "hypothesis": "Verify constraints before final answer",
                            "observable": "+5% Train F1",
                            "conflicts": "none",
                        },
                    ],
                    "select_nodes": [{"node_id": "l1", "additional_context": "Edit prompts/system.md"}],
                    "should_stop": False,
                    "stop_reason": "",
                }
            ),
            json.dumps({"result": "Train 0.70 vs 0.50.", "insight": "Two-pass check prevents near-miss answers."}),
            "Synthesized parent insight under 200 words.",
            json.dumps(
                {
                    "prune_nodes": [{"node_id": "1.2", "reason": "No gain"}],
                    "should_stop": False,
                    "stop_reason": "",
                }
            ),
        ]
    )

    def fake_ask(prompt):
        prompts_seen.append(prompt)
        return next(calls)

    def make_ctx():
        return SimpleNamespace(
            config={},
            state=None,
            record=lambda name, val: recorded.__setitem__(name, val),
            llm=SimpleNamespace(ask=fake_ask),
        )

    planner = ArborPlanner(max_evidence_chars=4000, max_attempts=2)
    distiller = ArborDistiller(max_attempts=2)
    propagator = ArborPropagator()
    decider = ArborDecider(max_attempts=2)

    # Plan mode (skills_enabled=True) + retry recovery
    plan_rep = planner.run(
        DiagnoseInput(parent=parent, rollout={}, stage_notes={"skills_enabled": True, "round_idx": 1}),
        make_ctx(),
    )
    assert "SKILL: Idea Drafting" in prompts_seen[0]
    assert "FORMAT REMINDER" in prompts_seen[1]
    plan_payload = json.loads(plan_rep.plan)
    assert len(plan_payload["add_nodes"]) == 2
    assert "Mechanism: Two-pass check" in plan_payload["add_nodes"][1]["hypothesis"]

    # Unified LLM distill mode returning 4-lock Insight
    insights = distiller.run(
        {
            "mode": "llm_distill",
            "parent": parent,
            "evidence_ids": ("cand-1",),
            "kind": "pattern",
            "node_id": "1.1",
            "hypothesis": "Two-pass check",
            "candidate_score": 0.7,
        },
        make_ctx(),
    )
    assert isinstance(insights, tuple) and len(insights) == 1 and isinstance(insights[0], Insight)
    assert insights[0].kind == "pattern"
    assert insights[0].evidence_ids == ("cand-1",)
    assert insights[0].summary.startswith("Two-pass check")

    # Propagate mode
    prop_rep = propagator.run(
        {
            "parent": parent,
            "ancestor_id": "1",
            "children_insights": "- [1.1]: works",
        },
        make_ctx(),
    )
    assert "Synthesized parent insight" in prop_rep.plan

    # Decide mode
    dec_rep = decider.run(
        {
            "parent": parent,
            "round_idx": 1,
            "merge_gate_summary": "MERGED 1.1",
        },
        make_ctx(),
    )
    assert json.loads(dec_rep.plan)["prune_nodes"][0]["node_id"] == "1.2"


def test_apply_plan_to_tree_temp_ids_deadlock_guard_and_flat_mode():
    tree = _sample_tree(max_depth=2)
    cfg = normalize_config({"max_tree_depth": 2, "branching_factor": 3})

    # Only a depth-1 node added without depth-2 child -> deadlock guard auto-expands to depth-2
    selected, _ = _apply_plan_to_tree(
        tree,
        {
            "prune_nodes": [],
            "add_nodes": [{"temp_id": "d1", "parent_id": "ROOT", "hypothesis": "Direction A"}],
            "select_nodes": [{"node_id": "d1", "additional_context": "focus"}],
            "should_stop": False,
        },
        config=cfg,
        slot_budget=1,
    )
    assert len(selected) == 1
    assert selected[0][0].id == "1.1"
    assert selected[0][0].depth == 2

    # Flat tree mode clamps everything directly to ROOT at depth 1
    flat_cfg = normalize_config({"flat_tree_mode": True})
    flat_tree = _sample_tree(max_depth=flat_cfg["max_tree_depth"])
    sel_flat, _ = _apply_plan_to_tree(
        flat_tree,
        {
            "prune_nodes": [],
            "add_nodes": [
                {"temp_id": "a", "parent_id": "ROOT", "hypothesis": "Flat A"},
                {"temp_id": "b", "parent_id": "a", "hypothesis": "Flat B"},
            ],
            "select_nodes": [{"node_id": "a"}, {"node_id": "b"}],
            "should_stop": False,
        },
        config=flat_cfg,
        slot_budget=2,
    )
    assert [n.id for n, _ in sel_flat] == ["1", "2"]
    assert all(n.depth == 1 for n, _ in sel_flat)


def test_format_diff_summary_includes_unified_diff_when_views_available():
    views = {
        "base": ScopeView(snapshot_id="base", files={"prompts/system.md": b"Line A\nLine B\n"}),
        "cand": ScopeView(snapshot_id="cand", files={"prompts/system.md": b"Line A\nLine B updated\n"}),
    }
    fake_runtime = SimpleNamespace(view=lambda sid: views[sid])
    summary = _format_diff_summary(
        {"diff": [{"path": "prompts/system.md", "kind": "modified"}]},
        runtime=fake_runtime,
        before_id="base",
        after_id="cand",
    )
    assert "- [modified] prompts/system.md" in summary
    assert "-Line B" in summary
    assert "+Line B updated" in summary


def test_searchqa_arbor_example_yaml_loads_cleanly(tmp_path):
    import yaml

    path = tmp_path / "arbor.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "name": "liteagent-searchqa-arbor",
                "target": {"kind": "agent", "backend": "liteagent"},
                "scope": {"editable": ["prompt"], "readonly": []},
                "orchestrator": {"preset": "arbor", "config": {"max_workers": 2}},
                "loop": {
                    "max_attempts": 2,
                    "scheduling": {"quotas": {"search": {"frontier": 2}, "compute": {"slots": 2}}},
                },
                "evaluation": {"benchmark": {"use": "searchqa", "profile": "smoke"}},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    experiment = load_experiment(path)
    config = experiment.get("config", experiment)
    assert config["orchestrator"]["use"] == "arbor"
    assert config["scope"]["editable"] == ["prompt"]
    assert config["orchestrator"]["config"]["max_workers"] == 2
    assert config["loop"]["scheduling"]["quotas"]["search"]["frontier"] == 2
    assert config["loop"]["scheduling"]["quotas"]["compute"]["slots"] == 2
