# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for Wallace RSI search policy, config, search tree rendering, and lineage."""

from __future__ import annotations

from random import Random

import pytest

from library.algorithms.wallace.config import normalize_config, prepare, validate_loop
from library.algorithms.wallace.lineage import compute_node_diff, lineage_payload
from library.algorithms.wallace.measurement import GapRules, Tally, measurement_step
from library.algorithms.wallace.sampling import SamplingRules, sample_focus
from library.algorithms.wallace.search_tree import draw_node_id, render_search_tree, tree_view
from library.algorithms.wallace.selection import finalists, rank_finalists
from library.algorithms.wallace.tree import BLANK_ROOT, SEED, Observation, PlacementRules, SearchTree

pytestmark = pytest.mark.unit


def _obs(passes: int, measured: int = 4, prefix: str = "e") -> Observation:
    ids = tuple(f"{prefix}:{idx}" for idx in range(measured))
    return Observation(Tally(measured=measured, passes=passes), ids)


def test_triage_measurement_step_inherits_or_escalates():
    rules = GapRules(task_episodes=4, gain_gap=2, pass_threshold=3, triage_tolerance=0.25)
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
    cfg = normalize_config({"proposal_concurrency": 2, "window_size": 2, "held_out_episodes": 2})
    assert cfg["held_out_episodes"] == 2
    with pytest.raises(ValueError):
        validate_loop(cfg, {"scheduling": {"quotas": {"search": {"frontier": 1}, "compute": {"slots": 1}}}})


def test_inherited_count_provenance_and_roundtrip():
    tasks = ("t1", "t2")
    tree = SearchTree(tasks, gap=GapRules(task_episodes=4, gain_gap=2, pass_threshold=3))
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
    from pathlib import Path

    import yaml

    raw = yaml.safe_load(Path("library/algorithms/wallace/recipe.yaml").read_text(encoding="utf-8"))
    cfg = normalize_config(raw["orchestrator"]["config"])
    assert cfg["proposal_concurrency"] == 1
    assert cfg["window_size"] == 1
    validate_loop(
        cfg,
        {"scheduling": {"quotas": {"search": {"frontier": 1}, "compute": {"slots": 1}}}},
    )


def test_all_inconclusive_seed_raises_invalid_evaluation():
    from library.algorithms.wallace.orchestrator import InvalidEvaluationResult, _Run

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
    from pathlib import Path

    from corsi.run.experiment import load_experiment
    from tests.support.paths import PROJECT

    path = Path(PROJECT) / "examples/searchqa_harness/variants/liteagent-sampled/liteagent-searchqa-wallace.yaml"
    experiment = load_experiment(path)
    config = experiment.get("config", experiment)
    assert config["orchestrator"]["use"] == "wallace"
    assert config["orchestrator"]["config"]["proposal_concurrency"] == 2
    assert config["orchestrator"]["config"]["window_size"] == 2
    assert config["loop"]["scheduling"]["quotas"]["search"]["frontier"] == 2
    assert config["loop"]["scheduling"]["quotas"]["compute"]["slots"] == 2
    assert set(config["orchestrator"]["operators"]) == {"optimize", "filter"}


def test_wallace_method_overlay_binds_optimize_and_filter():
    from copy import deepcopy
    from pathlib import Path

    from corsi.agents.registry import harness
    from corsi.run.evolution import compile_policy
    from corsi.run.experiment import load_experiment
    from corsi.run.harness import effective_resource_profile, resource_declaration
    from corsi.run.native_methods import configure
    from tests.support.paths import PROJECT

    path = Path(PROJECT) / "examples/searchqa_harness/variants/liteagent-sampled/liteagent-searchqa-wallace.yaml"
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
    assert operators["optimize"]["name"] == "WallaceAgentProposer"
    assert operators["filter"]["name"] == "WallacePackageGuard"
    assert operators["filter"]["config"]["layout"] == "liteagent"
    assert operators["filter"]["config"]["resource_policy"] == "code"


def test_audit_control_flow_selection_repetitions_and_blank_root_pass():
    from types import SimpleNamespace

    from library.algorithms.wallace.orchestrator import _Run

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
        gap=GapRules(task_episodes=4, gain_gap=2, pass_threshold=3),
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
            "items": [{"task_id": "v1", "status": "failed", "score_source": "failure", "scores": {"correct": 0}}],
        },
    )
    run._held_out_done(fake_res, SEED)
    assert run.state["held_out"][SEED]["v1"] == [False]


def test_plan_experiment_wallace_binds_tool_calling_agent_core_client(tmp_path, monkeypatch):
    import asyncio
    from pathlib import Path

    import openjiuwen.core.foundation.llm as llm
    import yaml

    from corsi.kernel.recipe import load_recipe
    from corsi.run.experiment import plan_experiment
    from corsi.substrate.metering.model_client import AgentCoreClient
    from tests.support.paths import PROJECT

    monkeypatch.setenv("OPENAI_API_KEY", "secret-must-not-leak")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://provider.invalid/v1")
    monkeypatch.setenv("WORKER_MODEL_NAME", "wallace-worker-model")

    path = Path(PROJECT) / "examples/searchqa_harness/variants/liteagent-sampled/liteagent-searchqa-wallace.yaml"
    planned = plan_experiment(path, tmp_path / "run")
    recipe = planned["recipe"]
    worker_client = recipe["worker"]["client"]
    assert worker_client["module"] == "corsi.substrate.metering.model_client"
    assert worker_client["name"] == "AgentCoreClient"
    cfg = worker_client["config"]
    assert cfg["api_key_env"] == "OPENAI_API_KEY"
    assert cfg["base_url_env"] == "OPENAI_BASE_URL"
    assert cfg["model_env"] == "WORKER_MODEL_NAME"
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

    from library.algorithms.wallace.proposer.model_bridge import BoundOpenJiuwenModel

    metered_like = SimpleNamespace(client=client, model_name="environment-selected-agent", invoke=client.invoke)
    bound_like = SimpleNamespace(_model=metered_like, invoke=client.invoke)
    oj_model = BoundOpenJiuwenModel(bound_like)
    assert oj_model.model_config.model_name == "wallace-worker-model"
    captured.pop("invoke", None)
    asyncio.run(oj_model.invoke([{"role": "user", "content": "hi"}], model="environment-selected-agent", tools=tools))
    assert captured["invoke"].get("model") != "environment-selected-agent"
    assert captured["invoke"]["tools"] == tools
