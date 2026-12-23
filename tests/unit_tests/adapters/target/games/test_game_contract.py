import json
from types import SimpleNamespace

import pytest

from corsi.adapters.benchmark.games.tasks import GameBenchmark


def test_algorithm_labels_follow_owned_metadata_without_renaming_ids(tmp_path):
    from corsi.adapters.target.games import Game

    player = tmp_path / "agents/example"
    player.mkdir(parents=True)
    descriptor = dict(players=[dict(id="example", policy="agents/example/policy.js")])
    (player / "metadata.json").write_text(json.dumps(dict(display_name="Beam Search v3")))
    assert Game.player_labels(tmp_path, descriptor) == {"example": "Beam Search v3"}


class Benchmark(GameBenchmark):
    grader_id, runtime_id = "example-grade", "example-engine"
    metrics = {"team.score": dict(failure_score=0)}


def test_split_sizes_can_differ_by_game_but_lists_are_explicit():
    seeds = dict(train=[31, 32], val=[41], test=[51, 52, 53, 54])
    config = Benchmark.normalize_game_config(dict(seed_sets=seeds), lambda c: dict(c))
    prepared = Benchmark.prepare_configured("slow-game", "v1", config, lambda c: dict(c))
    assert [t["public_input"]["seed"] for t in prepared["tasks"]] == [31, 32, 41, 51, 52, 53, 54]
    assert prepared["conditions"]["execution"]["rules"] == {}
    assert config["seed_sets"] == seeds
    with pytest.raises(ValueError):
        Benchmark.seed_sets(dict(train=[31], val=[31], test=[51]))


def test_game_execution_respects_declared_and_request_limits(monkeypatch, tmp_path):
    import importlib

    from corsi.adapters.target.games import Game

    module = importlib.import_module("corsi.adapters.target.games.game")
    observed = []

    class Process:
        state = {"scope_closed": True}
        process = SimpleNamespace(returncode=0)

        async def execute(self, *args, **kwargs):
            observed.append(kwargs["timeout"])
            return b"{}", b""

    class ExampleGame(Game):
        game_id = "example"

        def prepare(self, *args):
            return ["unused"], {}

        def finish(self, *args):
            return {}

        def practice(self, *args):
            raise NotImplementedError

    monkeypatch.setattr(module, "ProcessRun", Process)
    (tmp_path / "context").mkdir()
    (tmp_path / "context/game.json").write_text(
        json.dumps(dict(protocol="corsi-game/1", game_id="example", players=[]))
    )
    game = ExampleGame()
    game.run(tmp_path, tmp_path / "default", {}, {})
    game.execution_timeout = 600
    game.run(tmp_path, tmp_path / "kitchen", {}, {})
    game.run(tmp_path, tmp_path / "capped", {}, {}, timeout=1000)
    game.run(tmp_path, tmp_path / "short", {}, {}, timeout=30)
    assert observed == [180, 600, 600, 30]


def test_incomplete_game_cannot_publish_commit_marker(tmp_path):
    from corsi.adapters.target.games.tank import TankGame

    with pytest.raises(ValueError, match="completed games"):
        TankGame().publish(dict(complete=False), tmp_path, tmp_path / "run", "a" * 64, "invalid")
    assert not list(tmp_path.rglob("manifest.json"))
