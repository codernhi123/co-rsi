"""Task-owned tank execution and grading; group strategy stays generic."""

import hashlib
import json
import sys
from functools import partial
from pathlib import Path

from corsi.adapters.benchmark.games.tank import rules as package_rules
from corsi.adapters.benchmark.games.tank.rules import ROLES, VERSION, configuration
from corsi.adapters.target.games import Game
from corsi.adapters.target.games.game import execute_snapshot
from corsi.adapters.target.games.practice import GamePracticeService


class TankGame(Game):
    game_id = "tank"
    viewer_path = "context/viewer.html"

    def prepare(self, workspace, evidence, public_input, rules):
        if public_input.get("rules", rules) != rules:
            raise ValueError("Target rules differ from frozen Benchmark conditions")
        group = public_input.get("optimization_group") or {}
        order = group.get("order", list(ROLES))
        if len(order) != 4 or set(order) != set(ROLES):
            raise ValueError("Tank arena requires four declared roles")
        request = dict(
            seed=self.world_seed(public_input),
            rules=rules,
            capture=self.capture(public_input),
            output=str(evidence.resolve()),
            roster=[
                dict(id=r, source=(workspace / f"agents/{r}/policy.js").read_text(encoding="utf-8")) for r in order
            ],
        )
        return [sys.executable, str(workspace / "context/match.py")], request

    @staticmethod
    def finish(result, request, evidence):
        if result.get("complete") is not True or result.get("rules_version") != VERSION:
            raise ValueError("Invalid tank result identity or terminal state")
        if (
            result.get("seed") != request["seed"]
            or result.get("rules") != request["rules"]
            or result.get("reason") not in ("time_limit", "last_standing")
        ):
            raise ValueError("Invalid tank result identity or terminal state")
        if [p["id"] for p in result["roster"]] != [p["id"] for p in request["roster"]] or set(result["standings"]) != {
            p["id"] for p in request["roster"]
        }:
            raise ValueError("Invalid tank result identity or terminal state")
        if result["reason"] == "time_limit" and result["duration_ticks"] != request["rules"]["max_ticks"]:
            raise ValueError("Truncated tank match")
        for player, expected in zip(result["roster"], request["roster"], strict=True):
            if player["source_sha256"] != hashlib.sha256(expected["source"].encode()).hexdigest():
                raise ValueError("Wrong policy identity")
        return dict(result, replay=str(evidence / "replay.json"), training=str(evidence / "training.jsonl"))

    def practice(self, workspace, evidence, source, role, seed, order, ticks, *, timeout=None):
        result = self.run(
            workspace,
            evidence,
            dict(seed=seed, optimization_group=dict(order=order)),
            configuration(dict(max_ticks=ticks)),
            timeout=timeout,
            policy_override={role: source},
        )
        seat, trace, terrain = order.index(role), [], None
        for line in (evidence / "training.jsonl").read_text().splitlines():
            event = json.loads(line)
            if event["type"] == "decision" and event["seat"] == seat:
                observation = event["observation"]
                terrain = observation.get("map", terrain)
                trace.append(
                    dict(
                        tick=event["tick"],
                        observation=dict(observation, map=terrain),
                        action=event["action"],
                        fault=event["fault"],
                    )
                )
        return dict(
            schema_version=1,
            game_id=self.game_id,
            complete=True,
            rules_version=VERSION,
            role=role,
            seat=seat,
            seed=seed,
            duration_ticks=result["duration_ticks"],
            reason=result["reason"],
            standing=result["standings"][role],
            decisions=trace,
            policy_sha256=hashlib.sha256(source.encode()).hexdigest(),
            lifecycle=result["lifecycle"],
        )

    @staticmethod
    def viewer():
        return (Path(package_rules.__file__).parent / "context/viewer.html").read_text(encoding="utf-8")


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
            play=partial(TankGame().run, rules=self.config),
            timeout=timeout,
            viewer_path="context/viewer.html",
        )

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return configuration(config)


class PracticeService(GamePracticeService):
    roles = ROLES
    match_timeout = 120
    game_type = TankGame
