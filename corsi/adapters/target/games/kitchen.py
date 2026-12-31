"""Execute and verify Kitchen matches from frozen candidate snapshots."""

import dataclasses
import hashlib
import json
import sys
from functools import partial
from pathlib import Path

from corsi.adapters.benchmark.games import kitchen
from corsi.adapters.benchmark.games.kitchen.benchmark import Benchmark as KitchenBenchmark
from corsi.adapters.benchmark.games.kitchen.rules import (
    ENTRYPOINT,
    ROLES,
    SHIFT_TICKS,
    VERSION,
    configuration,
)
from corsi.adapters.target.games import Game
from corsi.adapters.target.games.game import execute_snapshot
from corsi.adapters.target.games.practice import GamePracticeService


class KitchenGame(Game):
    game_id = "kitchen"
    variant = "team"
    viewer_path = "context/viewer.html"
    execution_timeout = 600

    def prepare(self, workspace, evidence, public_input, rules):
        if public_input.get("rules", rules) != rules:
            raise ValueError("Target rules differ from frozen Benchmark conditions")
        group = public_input.get("optimization_group") or {}
        order = group.get("order", list(ROLES))
        if len(order) != 4 or set(order) != set(ROLES):
            raise ValueError("Kitchen requires four declared roles")
        descriptor = self.describe(workspace)
        if descriptor.get("schema_version") != 1 or descriptor.get("entrypoint") != ENTRYPOINT:
            raise ValueError("Unsupported Kitchen policy protocol")
        players = descriptor["players"]
        if len(players) != len(ROLES) or {p["id"] for p in players} != set(ROLES):
            raise ValueError("Kitchen requires four declared roles")
        agents = (workspace / "agents").resolve()
        policies = {p["id"]: (workspace / p["policy"]).resolve() for p in players}
        expected_count = 1 if self.variant == "self-play" else len(ROLES)
        if len(set(policies.values())) != expected_count or any(
            not path.is_relative_to(agents) for path in policies.values()
        ):
            raise ValueError("Kitchen workspace does not match the required lineup")
        # The task owns the world seed; group seeds arrange seats, never alter evaluation games.
        request = dict(
            seed=self.world_seed(public_input),
            rules=rules,
            capture=self.capture(public_input),
            output=str(evidence.resolve()),
            roster=[dict(id=role, source=(policies.get(role)).read_text(encoding="utf-8")) for role in order],
        )
        if "practice_ticks" in public_input:
            request["practice_ticks"] = public_input["practice_ticks"]
        return [sys.executable, str(workspace / "context/match.py")], request

    def finish(self, result, request, evidence):
        order = [player["id"] for player in request["roster"]]
        if (
            result.get("complete") is not True
            or result.get("schema_version") != 1
            or result.get("rules_version") != VERSION
        ):
            raise ValueError("Invalid kitchen result identity or terminal state")
        if (
            result.get("seed") != request["seed"]
            or result.get("rules") != request["rules"]
            or [player["id"] for player in result["roster"]] != order
        ):
            raise ValueError("Invalid kitchen result identity or terminal state")
        if set(result["standings"]) != set(order) or any(
            result["standings"][role]["seat"] != seat for seat, role in enumerate(order)
        ):
            raise ValueError("Invalid kitchen result identity or terminal state")
        expected_ticks = request.get("practice_ticks", SHIFT_TICKS)
        reason = "shift_complete" if expected_ticks == SHIFT_TICKS else "practice_limit"
        if result["duration_ticks"] != expected_ticks or result["reason"] != reason:
            raise ValueError("Truncated kitchen shift")
        for player, expected in zip(result["roster"], request["roster"], strict=True):
            if player["source_sha256"] != hashlib.sha256(expected["source"].encode()).hexdigest():
                raise ValueError("Wrong policy identity")
        return dict(
            result,
            lineup=self.variant,
            replay=str(evidence / "replay.json"),
            training=str(evidence / "training.jsonl"),
        )

    @staticmethod
    def viewer():
        return Path(kitchen.__file__).with_name("context").joinpath("viewer.html").read_text(encoding="utf-8")

    def practice(self, workspace, evidence, source, role, seed, order, ticks, *, timeout=None):
        result = self.run(
            workspace,
            evidence,
            dict(seed=seed, optimization_group=dict(order=order), practice_ticks=ticks),
            {},
            timeout=timeout,
            policy_override={role: source},
        )
        seat, trace = order.index(role), []
        for line in (evidence / "training.jsonl").read_text().splitlines():
            event = json.loads(line)
            if event["type"] == "decision" and event["seat"] == seat:
                observation = event["observation"]
                trace.append(
                    dict(tick=event["tick"], observation=observation, action=event["action"], fault=event["fault"])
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


class Target:
    retry_safe = True
    metering = "external"

    def __init__(self, config, directory):
        self.config = config
        self.directory = Path(directory)

    @classmethod
    def from_runtime(cls, config, runtime):
        return cls(config, runtime["directory"])

    def execute(self, snapshot_id, task, *, timeout):
        if "lineup" not in task.public_input:
            raise ValueError("Formal Kitchen tasks require an explicit lineup")
        if task.public_input["lineup"] != self.game_type.variant:
            raise ValueError("Kitchen Target does not match the Benchmark lineup")
        if "practice_ticks" in task.public_input:
            raise ValueError("Formal Kitchen tasks require a complete shift")
        return execute_snapshot(
            self.directory,
            snapshot_id,
            task,
            timeout=timeout,
            play=partial(self.game_type().run, rules=self.config),
            viewer_path=self.game_type.viewer_path,
        )

    game_type = KitchenGame
    execution_timeout = 600

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return configuration(config)


class SelfPlayGame(KitchenGame):
    variant = "self-play"

    def run(self, workspace, evidence, public_input, rules, *, timeout=None, policy_override=None):
        if policy_override:
            values = set(policy_override.values())
            if len(values) != 1 or set(policy_override) - set(ROLES):
                raise ValueError("Self-play requires one identical policy for every seat")
            source = next(iter(values))
            policy_override = {role: source for role in ROLES}
        return super().run(workspace, evidence, public_input, rules, timeout=timeout, policy_override=policy_override)

    def finish(self, result, request, evidence):
        result = super().finish(result, request, evidence)
        if len({p["source_sha256"] for p in result["roster"]}) != 1:
            raise ValueError("Self-play lineup contains different policies")
        return result


class SelfPlayTarget(Target):
    game_type = SelfPlayGame


HELDOUT = (*KitchenBenchmark.validation_seeds, *KitchenBenchmark.test_seeds)


class PracticeService(GamePracticeService):
    roles = ROLES
    game_type = KitchenGame
    max_ticks = SHIFT_TICKS
    match_timeout = 600
    heldout_seeds = HELDOUT

    def instructions(self):
        training_seed = KitchenBenchmark.training_seed(self.ctx.config.get("group_round", 0))
        while training_seed in self.heldout_seeds:
            training_seed += 1000000
        return (
            "Group practice: the other three seats keep "
            "their frozen parent policies and only your own "
            "agents/<role>/policy.js is swapped in, so measure "
            "your parent and candidate under identical settings. "
            f"This round's suggested training seed is {training_seed}; use it "
            "for exploration and compare parent/candidate on the same seed. "
            "Seed 17 is the fixed public self-validation seed, not an unbiased held-out result. "
            "Use seed 17, seat 0 and max_ticks 6300 for "
            "the delivery comparison; keep optimizing until "
            f"self-tested improvement. At most {self.maximum} requests. "
            f"Do not use Validation/Test seeds {self.heldout_seeds}. "
            "The response contains only your own observations, actions and the team standing."
        )


class SelfPlayPracticeService(PracticeService):
    policy_path = "agents/team/policy.js"
    game_type = SelfPlayGame

    def __init__(self, workspace, state, candidate, ctx, config, **limits):
        ctx = dataclasses.replace(ctx, config=dict(ctx.config, agent_id=ROLES[0]))
        # The isolated launcher owns this UID even though ArtifactAgent does not chown.
        limits["uid"] = int(config.get("worker_uid", "21000"))
        super().__init__(workspace, state, candidate, ctx, config, **limits)

    def instructions(self):
        return (
            "Self-play practice: every seat runs your submitted agents/team/policy.js, "
            "with independent JS memory and its own seat "
            "observation. There are no frozen baseline teammates. "
            "Use seed 17, seat 0 and max_ticks 6300 for the delivery comparison. "
            "Compare parent and candidate under identical settings; "
            "continue optimizing until self-tested improvement. "
            f"At most {self.maximum} requests. Forbidden held-out seeds: {self.heldout_seeds}. "
            "The response includes team score and the requested seat's actual observations/actions."
        )
