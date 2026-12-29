"""Tank engine rules and the isolated policy host."""

from pathlib import Path

import pytest

from corsi.adapters.benchmark.games.tank.context.engine import Arena, parse_packet
from tests.unit_tests.adapters.worker.continuous_session.session_inputs import (
    fixture_import_path as fixture_import_path,
)

ROOT = Path(__file__).resolve().parents[2]
CASE = ROOT / "examples/tank_arena"


def arena():
    rows = ["s" * 21] + ["s" + "." * 19 + "s" for _ in range(19)] + ["s" * 21]
    return Arena(0, map_rows=rows)


def step(a, packets=None):
    pending = a.begin_tick()
    a.advance({s: (packets or {}).get(s, {}) for s in pending})


def place(a, seat, cell, hull=1, turret=2):
    t = a.tanks[seat]
    t.cell, t.hull, t.turret = cell, hull, turret
    return t


def test_movement_takes_three_ticks_and_turn_go_consumes_body_slot():
    a = arena()
    t = place(a, 0, (5, 5), hull=0)
    step(a, {0: {"commands": [{"type": "turn", "side": "right"}, {"type": "go"}]}})
    assert t.cell == (5, 5) and t.movement is None
    step(a)
    assert t.position == pytest.approx((5.5 + 1 / 3, 5.5))
    assert a.observe(0)["me"]["cell"] == [6, 5]
    step(a)
    assert t.near_cell == (6, 5) and t.movement is not None
    step(a)
    assert t.cell == (6, 5) and t.movement is None


def test_frozen_observations_and_json_copies_cannot_modify_world():
    a = arena()
    obs = a.begin_tick()
    obs[0]["me"]["hp"] = 999
    obs[0]["map"][1] = "s" * 21
    a.advance({s: {} for s in obs})
    assert a.tanks[0].hp == 3 and a.grid[1][1] == "."
    step(a)
    assert 0 not in a.pending


def test_queue_blocks_body_but_moving_tank_can_fire():
    a = arena()
    t = place(a, 0, (5, 5))
    step(a, {0: {"commands": [{"type": "go"}, {"type": "fire"}, {"type": "turn", "side": "right"}]}})
    assert t.ammo == 3 and t.movement and t.queue[0]["type"] == "turn"
    step(a)
    assert t.hull == 1


def test_rejected_command_consumes_slot_and_removes_from_queue():
    a = arena()
    t = place(a, 0, (1, 1), hull=0)
    step(a, {0: {"commands": [{"type": "go"}, {"type": "turn", "side": "right"}]}})
    assert ["rejected", "go", "blocked_terrain"] in t.inbox
    assert t.hull == 0 and len(t.queue) == 1
    step(a)
    assert t.hull == 1


@pytest.mark.parametrize(
    "packet",
    [
        {"commands": [{"type": "aim", "dir": 8}]},
        {"commands": [{"type": "aim", "dir": True}]},
        {"commands": [{"type": "go", "extra": 1}]},
        {"commands": [{"type": "go"}] * 17},
        {"speech": ["a", "b"]},
        {"extra": 1},
        None,
    ],
)
def test_invalid_packet_is_atomic_and_recoverable(packet):
    a = arena()
    step(a, {0: packet})
    assert a.tanks[0].faults == 1 and a.tanks[0].skill == "shield" and not a.tanks[0].fault
    step(a)
    step(a, {0: {"commands": [{"type": "wait"}]}})
    assert a.tanks[0].calls == 2


def test_loadout_and_speech_validation():
    assert parse_packet({"loadout": "unknown", "speech": [" x " * 50]}, True)[2] == "shield"
    assert len(parse_packet({"speech": ["a" * 100]}, True)[1][0]) == 40
    with pytest.raises(ValueError):
        parse_packet({"loadout": "shield"}, False)


def test_visibility_hides_cloak_grass_and_private_state():
    a = arena()
    place(a, 0, (5, 5))
    rival = place(a, 1, (8, 5))
    a.grid[5][8] = "g"
    assert a.observe(0)["rivals"] == []
    rival.reveal_until = 5
    assert a.observe(0)["rivals"][0]["seat"] == 1
    assert "ammo" not in a.observe(0)["rivals"][0]
    rival.effects["cloak"] = 5
    assert a.observe(0)["rivals"] == []
    rival.cell = (6, 5)
    assert len(a.observe(0)["rivals"]) == 1
    a.grid[5][6] = "b"
    assert a.observe(0)["rivals"] == []


def test_supercover_blocks_one_opaque_corner_and_pickups_are_public():
    a = arena()
    place(a, 0, (5, 5))
    place(a, 1, (7, 7))
    a.grid[5][6] = "s"
    a.pickups.append(dict(kind="star", x=18, y=18))
    assert not a.visible((5, 5), (7, 7))
    assert a.observe(0)["pickups"] == [["star", 18.5, 18.5]]


def test_simultaneous_mutual_kill_and_respawn_timer():
    a = arena()
    x = place(a, 0, (5, 5), turret=2)
    y = place(a, 1, (6, 5), turret=6)
    x.hp = y.hp = 1
    # Two simultaneous blast sources exercise mutual deaths without opposing
    # shells cancelling at their midpoint before they reach the tanks.
    a.bombs = [dict(x=5, y=5, fuse=1, owner=0), dict(x=6, y=5, fuse=1, owner=1)]
    step(a)
    assert x.hp == y.hp == 0 and x.kills == y.kills == 1
    assert x.lives == y.lives == 2
    for _ in range(29):
        step(a)
    assert x.hp == 0
    step(a)
    assert x.hp == 3 and x.effects["spawn_guard"] == 19


def test_spawn_guard_shield_and_multi_attacker_credit():
    a = arena()
    t = a.tanks[0]
    t.effects["spawn_guard"] = 10
    a._damage({0: [(1, 4)]})
    assert t.hp == 3 and a.tanks[1].damage == 4
    t.effects = {"shield": 10}
    t.shield_hp = 2
    a._damage({0: [(1, 3)]})
    assert t.hp == 2 and t.shield_hp == 0
    a._damage({0: [(1, 1), (2, 1)]})
    assert t.hp == 0 and a.tanks[1].kills == a.tanks[2].kills == 1
    assert t.inbox[-1] == ["died", 1]


def test_bomb_origin_fuse_damage_and_cooldown():
    a = arena()
    t = place(a, 0, (5, 5))
    step(a, {0: {"commands": [{"type": "go"}, {"type": "bomb"}]}})
    assert a.bombs[0] == dict(x=5, y=5, owner=0, fuse=19)
    for _ in range(18):
        step(a)
    assert a.bombs[0]["fuse"] == 1
    step(a)
    assert not a.bombs and t.hp == 1 and t.bomb_cd == 39


def test_brick_durability_water_and_map_snapshot_refresh():
    a = arena()
    a.grid[5][6], a.bricks[(6, 5)] = "b", 2
    place(a, 0, (5, 5))
    step(a, {0: {"commands": [{"type": "fire"}]}})
    assert a.bricks[(6, 5)] == 1 and a.map_version == 0
    a.tanks[0].fire_cd = 0
    step(a)
    step(a, {0: {"commands": [{"type": "fire"}]}})
    assert a.grid[5][6] == "." and a.map_version == 1
    assert "map" in a.observe(0)
    a.grid[5][6] = "w"
    assert not a.passable(6, 5)


def test_pierce_and_steel_reflection():
    a = arena()
    place(a, 0, (5, 5))
    a.grid[5][6], a.bricks[(6, 5)] = "b", 2
    step(a, {0: {"loadout": "pierce", "commands": [{"type": "skill"}, {"type": "fire"}]}})
    step(a)
    assert a.grid[5][6] == "." and a.shells[0]["damage"] == 2 and not a.shells[0]["pierce"]
    b = arena()
    b.grid[4][6] = "s"
    b.shells = [dict(id=1, hx=11, hy=11, dir=1, owner=0, damage=1, pierce=False, bounces=0)]
    from collections import defaultdict

    b._shell_half(defaultdict(list), defaultdict(int))
    assert b.shells[0]["bounces"] == 1 and b.shells[0]["dir"] == 5


def test_supply_symmetry_score_ranking_and_fault_forfeit():
    a = arena()
    for _ in range(75):
        step(a)
    assert sum(p["kind"] == "star" for p in a.pickups) == 1
    assert sum(p["kind"] == "ammo" for p in a.pickups) == 4
    t = a.tanks[0]
    t.kills, t.stars, t.lives = 2, 3, 2
    assert t.score == 16 and a.standings()[0]["rank"] == 1
    a.lock(0, "policy_timeout")
    assert a.standings()[0]["rank"] == 4


@pytest.mark.parametrize("seed", list(range(10)))
def test_maps_are_reproducible_symmetric_and_have_connected_goals(seed):
    a = Arena(seed)
    assert a.initial_map == Arena(seed).initial_map
    asymmetric = [
        (x, y)
        for y in range(a.size)
        for x in range(a.size)
        if a.grid[y][x] != a.grid[x][a.size - 1 - y]
    ]
    assert not asymmetric, f"seed {seed} has asymmetric cells {asymmetric[:5]}"

    middle = a.size // 2
    goals = set(a.spawns) | {
        (middle, middle),
        (middle - 3, middle),
        (middle + 3, middle),
        (middle, middle - 3),
        (middle, middle + 3),
    }
    reachable = {a.spawns[0]}
    frontier = [a.spawns[0]]
    while frontier:
        x, y = frontier.pop()
        neighbors = ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1))
        for cell in neighbors:
            if cell not in reachable and a.passable(*cell):
                reachable.add(cell)
                frontier.append(cell)
    assert goals <= reachable, f"seed {seed} has unreachable goals {goals - reachable}"
