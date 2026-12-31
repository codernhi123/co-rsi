"""Current shared game contracts: fixed datasets, private practice and selected replay."""

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from corsi.adapters.benchmark.binding import create_instance, resolve_type
from corsi.kernel.assembly import PreparationCall, _validate_prepared
from corsi.kernel.recipe import load_recipe
from tests.support.paths import PROJECT

pytestmark = pytest.mark.live_env

ROOT = PROJECT


def game_workspace(tmp_path, game_id, source):
    workspace = tmp_path / game_id
    shutil.copytree(ROOT / source / "agents", workspace / "agents")
    shutil.copytree(
        ROOT / "corsi/adapters/benchmark/games" / game_id / "context",
        workspace / "context",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    if game_id == "kitchen":
        shutil.copytree(ROOT / source / "context", workspace / "context", dirs_exist_ok=True)
    return workspace


@pytest.mark.parametrize("game_id", ["tank", "tetris", "kitchen"])
def test_game_run_and_practice_use_same_public_contract(tmp_path, game_id):
    from corsi.adapters.target.games.kitchen import KitchenGame
    from corsi.adapters.target.games.tank import TankGame
    from corsi.adapters.target.games.tetris import TetrisGame

    game = {"tank": TankGame, "tetris": TetrisGame, "kitchen": KitchenGame}[game_id]()
    sources = {
        "tank": "examples/tank_arena/seed",
        "tetris": "examples/tetris_group/seed",
        "kitchen": "examples/kitchen_coop/seeds/team",
    }
    workspace = game_workspace(tmp_path, game_id, sources[game_id])
    descriptor = json.loads((workspace / "context/game.json").read_bytes())
    roles = [p["id"] for p in descriptor["players"]]
    role = roles[0]
    actions = dict(tank=dict(commands=[dict(type="wait")]), tetris=dict(index=0), kitchen={})
    source = (
        "export function act(o,s){return {action:{commands:[{type:s.commands.find(c=>c==='wait')}]}};}"
        if game_id == "tank"
        else "export function act(o,s){return {action:" + json.dumps(actions[game_id]) + "};}"
    )
    result = game.practice(workspace, tmp_path / "evidence", source, role, 17, roles, 300)
    assert result["schema_version"] == 1 and result["game_id"] == game_id
    assert result["complete"] and result["decisions"] and result["standing"]
    assert result["lifecycle"]["scope_closed"]
    assert all({"tick", "observation", "action", "fault"} <= d.keys() for d in result["decisions"])
    assert all(d["action"] == actions[game_id] for d in result["decisions"])
    assert not any("source" in d for d in result["decisions"])
    manifest = game.publish(result, tmp_path / "evidence", tmp_path / "run", "a" * 64, "showcase", workspace=workspace)
    exported = json.loads((tmp_path / "run" / manifest).read_bytes())
    assert exported["snapshot_id"] == "a" * 64 and exported["game_id"] == game_id
    import gzip

    folder = (tmp_path / "run" / manifest).parent
    assert exported["schema_version"] == 2
    assert json.loads(gzip.decompress((folder / "replay.json.gz").read_bytes()))
    assert not (folder / "replay.html").exists()
    assert not (tmp_path / "evidence/replay.json").exists()


def test_werewolf_policy_runs_without_host_node(monkeypatch):
    import asyncio

    from corsi.adapters.benchmark.games.werewolf.context.game.harness import load, transform

    monkeypatch.delenv("CORSI_NODE", raising=False)
    monkeypatch.setenv("PATH", "")
    policy = load(ROOT / "examples/werewolf_arena/seed/agents/liteagent-evidence")
    payload = dict(observation={"seat": 3}, memory={})
    assert asyncio.run(transform(policy, "prepare", payload))["observation"] == {"seat": 3}


def test_werewolf_development_is_ineligible_for_formal_scoring(tmp_path):
    from corsi.adapters.benchmark.games.werewolf.benchmark import Benchmark, DevelopmentBenchmark
    from corsi.adapters.target.games.werewolf import WerewolfGame
    from corsi.contracts.benchmark import AdapterError

    workspace = game_workspace(tmp_path, "werewolf", "examples/werewolf_arena/seed")
    rules = dict(mode="preview", decision_seconds=2, game_seconds=30, development_max_decisions=1)
    game = WerewolfGame()
    formal_input = dict(seed=99)
    development_input = dict(seed=99, evaluation_purpose="development")
    formal = game.run(workspace, tmp_path / "formal", formal_input, rules)
    development = game.run(workspace, tmp_path / "development", development_input, rules)
    assert formal["complete"] and formal["mode"] == "preview"
    assert formal["lifecycle"]["scope_closed"] and len(formal["roster"]) == 6
    assert formal["evaluation_kind"] == "formal"
    assert development["evaluation_kind"] == "development"
    formal_replay = json.loads((tmp_path / "formal/replay.json").read_bytes())
    development_replay = json.loads((tmp_path / "development/replay.json").read_bytes())
    assert formal_replay["reason"] != "development_limit"
    assert development_replay["reason"] == "development_limit"
    assert any(type(event["visibility"]) is int for event in formal_replay["events"])
    for result in (formal, development):
        assert result["token_usage"]["complete"] and result["token_usage"]["call_count"] == 0
    task = SimpleNamespace(public_input=development_input)
    assert Benchmark().grade(task, dict(payload=formal), timeout=1)["scores"]
    assert DevelopmentBenchmark().grade(task, dict(payload=development), timeout=1)["scores"]
    with pytest.raises(AdapterError, match="formal game"):
        Benchmark().grade(task, dict(payload=development), timeout=1)
    with pytest.raises(AdapterError, match="bounded self-tests"):
        DevelopmentBenchmark().grade(task, dict(payload=formal), timeout=1)
    manifest = game.publish(
        formal,
        tmp_path / "formal",
        tmp_path / "run",
        "a" * 64,
        "preview-showcase",
        workspace=workspace,
        purpose="showcase",
    )
    published = json.loads((tmp_path / "run" / manifest).read_text())
    assert published["game_id"] == "werewolf" and published["seed"] == 99
    assert published["purpose"] == "showcase"


def test_game_target_executes_frozen_snapshot_scores_and_publishes(tmp_path):
    from corsi.adapters.benchmark.games.tank.benchmark import Benchmark
    from corsi.adapters.target.games.tank import Target
    from corsi.kernel.assembly import _source_snapshot
    from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore

    config = load_recipe(ROOT / "examples/tank_arena/baseline.yaml").config
    source = tmp_path / "candidate"
    shutil.copytree(Path(config["target"]["source"]) / "agents", source / "agents")
    config["target"]["source"] = str(source)
    policy = source / "agents/hunter/policy.js"
    policy.write_text(policy.read_text() + "\n// replacement for frozen snapshot test\n")
    run = tmp_path / "run"
    store = SnapshotStore(run, FileRules(lambda path: True, "game-contract-test"))
    snapshot = _source_snapshot(config["target"], config["scope"])
    store.save(snapshot)
    assert snapshot.files["agents/hunter/policy.js"].content == policy.read_bytes()
    assert not {"context/task.json", "context/learning.py", "context/KNOWLEDGE.md"} & snapshot.files.keys()
    context = Path(config["target"]["context"])
    assert snapshot.files["context/RULES.md"].content == (context / "RULES.md").read_bytes()
    shutil.rmtree(source)
    rules = dict(map_size=21, max_ticks=300, lives=3)
    target = Target.from_runtime(rules, dict(directory=str(run)))
    task = SimpleNamespace(
        task_id="tank-test", content_id="tank-test-101", split="val", public_input=dict(seed=101, rules=rules)
    )
    conflicting = SimpleNamespace(**vars(task))
    conflicting.public_input = dict(seed=101, rules=dict(rules, lives=2))
    with pytest.raises(ValueError, match="differ from frozen Benchmark"):
        target.execute(snapshot.snapshot_id, conflicting, timeout=60)
    result = target.execute(snapshot.snapshot_id, task, timeout=60)
    assert result["status"] == "completed"
    assert result["token_usage"]["call_count"] == 0
    grader = Benchmark.create(Benchmark.prepare(rules, None), None)
    scores = grader.grade(task, dict(status=result["status"], payload=result["output"]), timeout=10)["scores"]
    assert scores and all(value >= 0 for value in scores.values())
    assert "rollout" not in result["output"]
    assert not (run / "game-rollouts").exists()
    assert not list((run / "task-evidence").rglob("replay*"))
    assert not list((run / "task-evidence").rglob("training*"))
    assert result["output"]["lifecycle"]["scope_closed"]


@pytest.mark.parametrize(
    ("recipe_path", "benchmark_name"),
    [
        ("examples/tank_arena/baseline.yaml", "tank"),
        ("examples/tank_arena/recipe-container.yaml", "tank"),
        ("examples/tetris_group/recipe-container.yaml", "tetris"),
        ("examples/werewolf_arena/recipe-container.yaml", "werewolf"),
    ],
)
def test_official_game_recipe_loads_registered_benchmark(recipe_path, benchmark_name, tmp_path):
    config = load_recipe(ROOT / recipe_path).config
    binding = config["evaluation"]["benchmark"]
    benchmark = resolve_type(dict(use=benchmark_name))
    assert resolve_type(binding) is benchmark
    prepared = PreparationCall.prepare(
        binding, dict(directory=str(tmp_path), run_id="game", execution_id="prepare", deadline=None)
    )
    tasks = _validate_prepared(prepared, tmp_path, config)
    assert {task.split for task in tasks} == {"train", "val", "test"}
    assert isinstance(create_instance(benchmark, prepared, None), benchmark)


def test_game_context_rejects_source_shadowing_and_editable_material(tmp_path):
    from corsi.kernel.assembly import RunConflict, _source_snapshot

    config = load_recipe(ROOT / "examples/tank_arena/recipe-container.yaml").config
    target = config["target"]
    source = tmp_path / "source"
    target["source"] = str(source)
    (source / "context").mkdir(parents=True)
    shadow = source / "context/match.py"
    shadow.write_text("shadow")
    with pytest.raises(RunConflict, match="reserved context namespace"):
        _source_snapshot(target, config["scope"])
    shadow.unlink()
    case_material = source / "context/task.json"
    case_material.write_text("case task")
    snapshot = _source_snapshot(target, config["scope"])
    assert snapshot.files["context/task.json"].content == b"case task"
    assert "context/match.py" in snapshot.files
    formal = sorted(path for path in snapshot.files if path != "context/task.json")
    scope = dict(editable=["context/task.json"], readonly=formal, no_access=[])
    with pytest.raises(RunConflict, match="requires readonly Scope"):
        _source_snapshot(target, scope)


def test_tetris_terminal_ranking_distinguishes_winner_survivors_and_ties():
    from corsi.adapters.benchmark.games.tetris.rules import standings

    assert standings(100, dict(winner=None, survivor=None, a=80, b=80, c=30), "winner") == {
        "winner": dict(rank=1, survival_ticks=100),
        "survivor": dict(rank=2, survival_ticks=100),
        "a": dict(rank=3.5, survival_ticks=80),
        "b": dict(rank=3.5, survival_ticks=80),
        "c": dict(rank=5, survival_ticks=30),
    }
    with pytest.raises(ValueError, match="Invalid winner"):
        standings(100, {"eliminated": 80}, "eliminated")


def test_tetris_formal_target_composes_execution_without_practice(tmp_path, monkeypatch):
    from corsi.adapters.benchmark.games.tetris.benchmark import Benchmark
    from corsi.adapters.target.games import Game, tetris
    from corsi.contracts.benchmark import Task
    from corsi.kernel.assembly import _source_snapshot
    from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore

    config = load_recipe(ROOT / "examples/tetris_group/recipe-container.yaml").config
    snapshot = _source_snapshot(config["target"], config["scope"])
    store = SnapshotStore(tmp_path, FileRules(lambda _: True, "tetris-formal-test"))
    store.save(snapshot)
    prepared = Benchmark.prepare({}, None)
    task = Task(**next(t for t in prepared["tasks"] if t["split"] == "val"))

    def unavailable():
        pytest.fail("Formal Target constructed the optional practice and export adapter")

    monkeypatch.setattr(tetris, "TetrisGame", unavailable)
    target = tetris.Target.from_runtime({}, dict(directory=str(tmp_path)))
    assert not isinstance(target, Game)
    assert not hasattr(target, "practice")
    result = target.execute(snapshot.snapshot_id, task, timeout=60)
    assert result["status"] == "completed"
    assert result["output"]["lifecycle"]["scope_closed"]
    scores = Benchmark.create(prepared, None).grade(
        task, dict(status=result["status"], payload=result["output"]), timeout=10
    )
    assert 1 <= scores["scores"]["expectimax.rank"] <= 6
    assert "rollout" not in result["output"]
    assert not (tmp_path / "game-rollouts").exists()
    assert not list((tmp_path / "task-evidence").rglob("replay*"))
    assert not list((tmp_path / "task-evidence").rglob("training*"))
