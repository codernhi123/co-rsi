# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Execute native Werewolf games through the shared game Target."""

import hashlib
import json
import os
import sys
import time
from functools import partial
from pathlib import Path

from corsi.adapters.benchmark.games.werewolf import benchmark as game_benchmark
from corsi.adapters.benchmark.games.werewolf.benchmark import METRICS
from corsi.adapters.benchmark.games.werewolf.context.game.game import LANES
from corsi.adapters.target.games import Game as GameInterface
from corsi.adapters.target.games.game import execute_snapshot
from corsi.substrate.configuration import fields
from corsi.substrate.process.environment import clean_child_environment
from corsi.substrate.process.slots import resource_slot


class WerewolfGame(GameInterface):
    game_id = "werewolf"
    viewer_path = "context/viewer.html"
    execution_timeout = 3630
    output_limit = 1024 * 1024

    @staticmethod
    def execution_environment():
        env = clean_child_environment(preserve_host_pythonpath=False)
        env.update(PYTHONDONTWRITEBYTECODE="1")
        return env

    @staticmethod
    def working_directory(workspace, evidence):
        return workspace

    @staticmethod
    def requires_managed_model_calls(rules):
        return rules.get("mode", "native") == "native"

    def prepare(self, workspace, evidence, public_input, rules):
        from corsi.adapters.benchmark.games.werewolf.context.game.harness import dumps, load

        config = Target.normalize_config(rules, base_dir=None)
        order = (public_input.get("optimization_group") or {}).get("order", [p["id"] for p in LANES])
        if len(order) != len(LANES) or set(order) != {p["id"] for p in LANES}:
            raise ValueError("Task requires the declared harness agents")
        payload = dict(
            {k: v for k, v in config.items() if k not in ("resource_directory", "resource_slots")},
            capture=self.capture(public_input),
            development=public_input.get("evaluation_purpose") == "development",
            group=dict(seed=self.world_seed(public_input), order=order),
            cohort=public_input.get("cohort", 0),
            output=str(evidence.resolve()),
            roster=[dict(id=name, source=dumps(load(workspace / "agents" / name))) for name in order],
        )
        return [sys.executable, str(workspace / "context/tools/match.py")], payload

    @staticmethod
    def finish(output, request, evidence):
        record = output.pop("identity", None) or json.loads((evidence / "replay.json").read_bytes())
        from corsi.adapters.benchmark.games.werewolf.context.game.harness import digest

        expected = {p["id"]: digest(json.loads(p["source"])) for p in request["roster"]}
        if set(output["metrics"]) != set(METRICS) or output["mode"] != request["mode"]:
            raise ValueError("Werewolf result identity mismatch")
        if (
            record["seed"] != request["group"]["seed"]
            or record["products"] != expected
            or [p["id"] for p in record["lineup"]] != request["group"]["order"]
        ):
            raise ValueError("Werewolf result identity mismatch")
        lane_backends = {lane["id"]: lane["backend"] for lane in LANES}
        override = request.get("backend_override")
        expected_backends = (
            [override] * len(LANES)
            if override
            else [lane_backends.get(name) for name in request["group"]["order"]]
        )
        if [p.get("backend") for p in record["lineup"]] != expected_backends:
            raise ValueError("Werewolf result identity mismatch")
        expected_kind = "development" if request["development"] else "formal"
        if record.get("evaluation_kind") != expected_kind or output.get("evaluation_kind") != expected_kind:
            raise ValueError("Development and formal results cannot be interchanged")
        from corsi.adapters.target.games.usage import aggregate_calls

        audits = [json.loads(path.read_bytes()).get("usage") for path in evidence.glob("seat-*/audit-*.json")]
        usage = aggregate_calls(audits, expected_calls=(0 if request["mode"] == "preview" else record["player_calls"]))
        usage.update(provider="native_gameplay", model=os.environ.get("MODEL_NAME", ""))
        return dict(
            output,
            complete=True,
            token_usage=usage,
            duration_ticks=output.get("duration_ticks", len(record.get("events", []))),
            roster=[
                dict(id=p["id"], source_sha256=hashlib.sha256(p["source"].encode()).hexdigest())
                for p in request["roster"]
            ],
        )

    def run(self, workspace, evidence, public_input, rules, *, timeout=None, policy_override=None):
        config = Target.normalize_config(rules, base_dir=None)
        started = time.monotonic()
        limit = timeout or self.execution_timeout
        with resource_slot(config["resource_directory"], config["resource_slots"], deadline=started + limit):
            admitted = time.time()
            result = super().run(
                workspace,
                evidence,
                public_input,
                config,
                timeout=limit - (time.monotonic() - started),
                policy_override=policy_override,
            )
        return dict(result, admitted_at=admitted)

    def practice(self, workspace, evidence, source, role, seed, order, ticks, *, rules=None):
        if role not in {p["id"] for p in LANES} or set(order) != {p["id"] for p in LANES}:
            raise ValueError("Unknown Harness role")
        from corsi.adapters.benchmark.games.werewolf.context.game.harness import dumps, load

        if (workspace / "agents" / role / "system.md").is_file():
            product = load(workspace / "agents" / role)
            product["system"] = source
            source = dumps(product)
        else:
            json.loads(source)
        result = self.run(
            workspace,
            evidence,
            dict(seed=seed, evaluation_purpose="development", optimization_group=dict(order=order)),
            rules or {},
            policy_override={role: source},
        )
        record = json.loads((evidence / "replay.json").read_bytes())
        seat = order.index(role)
        visible = [
            {k: v for k, v in e.items() if k != "evidence"}
            for e in record["events"]
            if e.get("visibility") in ("public", seat)
        ]
        return dict(
            schema_version=1,
            game_id=self.game_id,
            complete=True,
            role=role,
            seat=seat,
            seed=seed,
            duration_ticks=result["duration_ticks"],
            standing=dict(development_score=result["development_metrics"][role + ".development_score"]),
            evaluation_kind="development",
            decisions=visible,
            lifecycle=result["lifecycle"],
        )

    @staticmethod
    def viewer():
        return (Path(game_benchmark.__file__).parent / "context/viewer.html").read_text(encoding="utf-8")


class Target:
    retry_safe = True
    metering = "external"
    execution_timeout = 3630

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
            play=partial(WerewolfGame().run, rules=self.config),
            timeout=timeout,
            viewer_path="context/viewer.html",
        )

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(
            config,
            dict(
                mode="native",
                decision_seconds=120,
                game_seconds=3600,
                resource_directory=None,
                resource_slots=1,
                development_max_decisions=16,
                backend_override=None,
            ),
        )
        if result["mode"] not in ("preview", "native") or min(result["decision_seconds"], result["game_seconds"]) <= 0:
            raise ValueError("Invalid task mode or game limits")
        if type(result["development_max_decisions"]) is not int or result["development_max_decisions"] < 1:
            raise ValueError("development_max_decisions must be positive")
        if result["backend_override"] not in (None, "liteagent"):
            raise ValueError("backend_override must be null or 'liteagent'")
        return result
