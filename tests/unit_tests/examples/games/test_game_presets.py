import json
import random
import shutil
from importlib import import_module

import pytest

from corsi.adapters.benchmark.binding import resolve_type
from corsi.adapters.benchmark.games.kitchen.rules import ROLES as KITCHEN_PLAYERS
from corsi.adapters.benchmark.games.werewolf.context.game.game import LANES as WEREWOLF_LANES
from tests.support.paths import PROJECT as ROOT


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


@pytest.mark.parametrize(
    "name,source,game_name,config,val_seeds,test_seeds,seat_count,players",
    [
        pytest.param(
            "kitchen",
            "examples/kitchen_coop/seeds/team",
            "KitchenGame",
            {},
            [101, 211, 307],
            [1009],
            4,
            KITCHEN_PLAYERS,
            id="kitchen",
        ),
        pytest.param(
            "werewolf",
            "examples/werewolf_arena/seed",
            "WerewolfGame",
            {"cohorts": 1},
            [101],
            [1009],
            6,
            tuple(lane["id"] for lane in WEREWOLF_LANES),
            id="werewolf",
        ),
    ],
)
def test_game_presets_freeze_validation_test_worlds_and_rotations(
    tmp_path,
    name,
    source,
    game_name,
    config,
    val_seeds,
    test_seeds,
    seat_count,
    players,
):
    reference = dict(use=name, variant="team") if name == "kitchen" else dict(use=name)
    benchmark = resolve_type(reference)
    tasks = benchmark.prepare(benchmark.resolve_config(config, base_dir=ROOT), None)["tasks"]
    assert [task["public_input"]["seed"] for task in tasks if task["split"] == "val"] == val_seeds
    heldout = [task for task in tasks if task["split"] == "test"]
    assert {task["public_input"]["seed"] for task in heldout} == set(test_seeds)
    assert len({task["content_id"] for task in tasks}) == len(tasks)

    lineup = list(players)
    assert len(lineup) == len(set(lineup)) == seat_count
    if name != "werewolf":
        random.Random(17).shuffle(lineup)
    expected_orders = [lineup[seat:] + lineup[:seat] for seat in range(seat_count)]
    for seed in test_seeds:
        orders = [
            task["public_input"]["optimization_group"]["order"]
            for task in heldout
            if task["public_input"]["seed"] == seed
        ]
        assert len(orders) == seat_count, f"{name} seed {seed} must cover {seat_count} seats"
        assert orders == expected_orders, f"{name} seed {seed} has incorrect seat rotations"

    with pytest.raises(ValueError, match="self-validation"):
        benchmark.resolve_config(dict(config, seed_sets=dict(train=[31], val=[17])), base_dir=ROOT)
    workspace = game_workspace(tmp_path, name, source)
    descriptor = json.loads((workspace / "context/game.json").read_bytes())
    order = [player["id"] for player in descriptor["players"]]
    evidence = tmp_path / game_name
    evidence.mkdir()
    module = import_module(f"corsi.adapters.target.games.{name}")
    _, request = getattr(module, game_name)().prepare(
        workspace,
        evidence,
        dict(seed=101, optimization_group=dict(seed=999, order=order)),
        {},
    )
    assert request.get("seed", request.get("group", {}).get("seed")) == 101
