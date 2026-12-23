# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run and validate the Tetris engine."""

import hashlib
import json
import shutil
from functools import partial
from pathlib import Path

from corsi.adapters.benchmark.games.tetris.rules import LANES, RULES, standings
from corsi.adapters.target.games import Game
from corsi.adapters.target.games.game import capture_mode, execute_snapshot, run_match, world_seed
from corsi.adapters.target.games.practice import GamePracticeService
from corsi.substrate.configuration import fields


def prepare(workspace, evidence, public_input, rules):
    plan = public_input.get("optimization_group") or dict(seed=public_input.get("seed", 17), order=list(LANES))
    order = plan["order"]
    if len(order) != 6 or set(order) != set(LANES):
        raise ValueError("Tetris requires the six declared players")
    tools = workspace / "context/tools"
    for source, name in [
        (tools / "tetris_arena/arena.mjs", "arena.mjs"),
        (tools / "tetris_battle/policy-host.mjs", "policy-host.mjs"),
        (workspace / "context/game/engine.js", "engine.mjs"),
    ]:
        shutil.copyfile(source, evidence / name)
    seed = world_seed(public_input)
    request = dict(
        seed=seed,
        roster=[dict(id=r, source=(workspace / f"agents/{r}/policy.mjs").read_text(encoding="utf-8")) for r in order],
        training=capture_mode(public_input) == "training",
        capture=capture_mode(public_input),
        **dict(RULES, **rules),
    )
    return ["node", str(evidence / "arena.mjs")], request


def finish(game, request, evidence):
    record = game["record"]
    end = record["durationTicks"]
    if set(game["eliminations"]) != {p["id"] for p in request["roster"]} or record["seed"] != request["seed"]:
        raise ValueError("Tetris result identity mismatch")
    if not game["invalid"] and not record["result"]["finished"] and end != request["maxTicks"]:
        raise ValueError("Truncated Tetris match")
    scores = None if game["invalid"] else standings(end, game["eliminations"], record["result"]["winnerId"])
    if request["capture"] != "result":
        (evidence / "replay.json").write_text(json.dumps(game), encoding="utf-8")
    for name in ("arena.mjs", "policy-host.mjs", "engine.mjs"):
        (evidence / name).unlink(missing_ok=True)
    return dict(
        standings=scores,
        invalid=game["invalid"],
        replay=str(evidence / "replay.json"),
        duration_ticks=end,
        complete=not bool(game["invalid"]),
    )


def play(workspace, evidence, public_input, rules, *, timeout):
    return run_match(
        workspace, evidence, public_input, rules, game_id="tetris", prepare=prepare, finish=finish, timeout=timeout
    )


class TetrisGame(Game):
    """Descriptor entry for exported practice and standalone showcases."""

    game_id = "tetris"
    prepare = staticmethod(prepare)
    finish = staticmethod(finish)

    def practice(self, workspace, evidence, source, role, seed, order, ticks, *, timeout=None):
        result = self.run(
            workspace,
            evidence,
            dict(seed=seed, optimization_group=dict(seed=seed, order=order)),
            dict(maxTicks=ticks),
            timeout=timeout,
            policy_override={role: source},
        )
        replay = json.loads((evidence / "replay.json").read_bytes())
        decisions = [
            dict(
                tick=d["tick"],
                observation=d["snapshot"],
                action_space=dict(type="discrete", actions=d["actions"]),
                action=dict(index=d["index"]),
                fault=d.get("error"),
                snapshot=d["snapshot"],
                actions=d["actions"],
                index=d["index"],
            )
            for d in replay["decisions"]
            if d["player"] == role and "snapshot" in d
        ]
        return dict(
            schema_version=1,
            game_id=self.game_id,
            complete=result["complete"],
            role=role,
            seat=order.index(role),
            seed=seed,
            duration_ticks=result["duration_ticks"],
            standing=(result["standings"] or {}).get(role),
            decisions=decisions,
            policy_sha256=hashlib.sha256(source.encode()).hexdigest(),
            lifecycle=result["lifecycle"],
        )


class Target:
    retry_safe = True
    metering = "external"
    execution_timeout = 180

    def __init__(self, config=None, directory=None):
        self.config = dict(config or {})
        self.directory = directory

    @classmethod
    def from_runtime(cls, config, runtime):
        return cls(config, Path(runtime["directory"]))

    def execute(self, snapshot_id, task, *, timeout):
        return execute_snapshot(
            self.directory,
            snapshot_id,
            task,
            play=partial(play, rules=self.config),
            timeout=min(timeout, self.execution_timeout),
        )

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(config, {})


class PracticeService(GamePracticeService):
    roles = tuple(LANES)
    policy_name = "policy.mjs"
    game_type = TetrisGame
    max_ticks = 18000
    min_seed = 1
