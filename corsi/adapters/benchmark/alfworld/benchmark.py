# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Replay task-bound actions against the frozen household, never a claimed reward."""

import asyncio
import sys
from pathlib import Path

from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.contracts.benchmark import (
    AdapterError,
    Task,
    execution_spec,
    metric,
    observed_tokens,
    prepared_benchmark,
)
from corsi.substrate.configuration import fields
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.process.supervision import ExecutionUncertain

from .data import (
    COUNTS,
    PINS_SHA,
    VERSION,
    check_counts,
    native_sha,
    resolve_paths,
    selected_pins,
    selection_options,
    verified_games,
)
from .process import run_simulator
from .simulator import LIMIT, VERSIONS, validate_actions

GRADER = f"alfworld:{VERSION}:won-{LIMIT}:v1"
RUNTIME = digest(encode(dict(grader=GRADER, versions=VERSIONS, selection=PINS_SHA)))
PROMPT = (
    "Solve the household task below using alfworld_step. Choose one admissible command per call. "
    "Every action, even an invalid command, consumes one of 50 steps. Stop when done and give a short final reply."
)


def runtime_id(config):
    members = config.get("members")
    counts = check_counts(config.get("counts", COUNTS), members)
    if members is not None:
        return digest(encode(dict(runtime=RUNTIME, members=members)))
    return RUNTIME if counts == COUNTS else digest(encode(dict(runtime=RUNTIME, counts=counts)))


def expected_games(config):
    if "members" not in config:
        return {name: sha for name, _, sha in selected_pins(config.get("counts", COUNTS))}
    # Native IDs embed the digest verified against the pinned index during prepare.
    published = {name: sha for name, _, sha in selected_pins(COUNTS)}
    return {
        name: published.get(name) or native_sha(name)
        for split in COUNTS
        for name in config["members"][split]
    }


def identity(task, snapshot_id):
    return dict(
        snapshot_id=snapshot_id,
        task_id=task.task_id,
        content_id=task.content_id,
        repetition=task.repetition,
        split=task.split,
        runtime=RUNTIME,
    )


def receipt(answer, expected):
    value = load_json_strict(answer)
    if not isinstance(value, dict) or value.keys() != {"identity", "actions"} or value["identity"] != expected:
        raise ValueError("Invalid ALFWorld episode identity or fields")
    return validate_actions(value["actions"])


class ALFWorldBenchmark:
    metering = "none"
    no_model = True
    retry_safe = True
    grading_timeout = 60
    grader_id = GRADER
    metrics = {
        "success": dict(
            metric("Goal success", "TextWorld goal reached within 50 actions", failure_score=0), zero_is_failure=True
        ),
        "tokens": observed_tokens(),
    }

    @classmethod
    def implementation_dependencies(cls, config):
        return (verified_games, validate_actions, run_simulator)

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        options = fields(
            config,
            {"alfworld_python": sys.executable, "counts": COUNTS, **selection_options(config)},
            required=("manifest",),
        )
        check_counts(options["counts"], options.get("members"))
        return resolve_paths(options, base_dir)

    @classmethod
    def input_resources(cls, config):
        return [
            dict(field="manifest", path=config["manifest"], kind="file"),
            dict(field="games", path=str(Path(config["manifest"]).parent / "games"), kind="directory"),
            dict(field="alfworld_python", path=config["alfworld_python"], kind="file"),
        ]

    @classmethod
    def prepare(cls, config, context):
        games, tasks = {}, []
        for name, payload in verified_games(config["manifest"], config.get("counts", COUNTS), config.get("members")):
            sha = digest(payload)
            games[name] = context.write_bytes(f"public/alfworld/{sha}.json", payload)
            tasks.append(
                Task(
                    name,
                    sha,
                    name.split(":")[0],
                    {"prompt": PROMPT},
                    execution_input={"environment": {"game": games[name]}},
                )
            )
        return prepared_benchmark(
            tasks=tasks,
            public_artifacts=list(games.values()),
            private_artifacts=[],
            grader_id=GRADER,
            runtime_id=runtime_id(config),
            metrics=cls.metrics,
            primary_metric="success",
            execution=dict(
                workspace=dict(
                    kind="interactive_env",
                    provider="corsi.adapters.benchmark.alfworld.environment:ALFWorldEnvironment",
                    config=dict(python=config["alfworld_python"]),
                ),
                result=dict(kind="env_artifacts", artifact_name="alfworld_episode"),
                alfworld=dict(games=games, python=config["alfworld_python"]),
            ),
            grading=dict(versions=VERSIONS, max_steps=LIMIT),
        )

    @classmethod
    def create(cls, prepared, context):
        conditions = prepared["conditions"]
        required = dict(
            grader_id=GRADER,
            runtime_id=runtime_id(context.config),
            metrics=cls.metrics,
            primary_metric="success",
            grading=dict(versions=VERSIONS, max_steps=LIMIT),
        )
        if any(conditions.get(key) != value for key, value in required.items()):
            raise ValueError("ALFWorld grading conditions changed")
        spec = execution_spec(conditions["execution"])
        if spec != dict(
            workspace=dict(
                kind="interactive_env",
                provider="corsi.adapters.benchmark.alfworld.environment:ALFWorldEnvironment",
                config=dict(python=context.config["alfworld_python"]),
            ),
            result=dict(kind="env_artifacts", artifact_name="alfworld_episode"),
        ):
            raise ValueError("ALFWorld execution contract changed")
        world = conditions["execution"]["alfworld"]
        if world["python"] != context.config["alfworld_python"]:
            raise ValueError("ALFWorld simulator interpreter changed")
        expected = expected_games(context.config)
        if {k: ref["sha256"] for k, ref in world["games"].items()} != expected:
            raise ValueError("ALFWorld prepared games changed")
        if any(ref not in prepared["public_artifacts"] for ref in world["games"].values()):
            raise ValueError("Undeclared ALFWorld resource")
        tasks = [
            Task(
                name,
                sha,
                name.split(":")[0],
                {"prompt": PROMPT},
                execution_input={"environment": {"game": world["games"][name]}},
            ).to_record()
            for name, sha in expected.items()
        ]
        if prepared["tasks"] != tasks:
            raise ValueError("ALFWorld task order or identity changed")
        return cls(context, world)

    def __init__(self, context, world):
        self.context, self.world = context, world

    def grade(self, task, result, *, timeout):
        try:
            ref = self.world["games"][task.task_id]
            expected = identity(task, result["snapshot_id"])
            if task.content_id != ref["sha256"] or task.split != task.task_id.split(":")[0]:
                raise ValueError("ALFWorld game mismatch")
            if result["status"] != "completed" or any(
                result[key] != expected[key] for key in ("task_id", "content_id", "repetition")
            ):
                raise ValueError("ALFWorld execution mismatch")
            episode_bytes = self.context.read_execution_artifact(result, "alfworld_episode")
            actions = receipt(episode_bytes, expected)
            game = load_json_strict(self.context.read_artifact(ref))
            report = asyncio.run(
                run_simulator(self.world["python"], dict(game=game, actions=actions), self.context.directory, timeout)
            )
            if not isinstance(report, dict) or not isinstance(report.get("won"), bool):
                raise ValueError("Missing ALFWorld goal result")
            if type(report.get("steps")) is not int or report["steps"] != len(actions):
                raise ValueError("Invalid ALFWorld replay length")
        except ExecutionUncertain:
            raise
        except (KeyError, TypeError, ValueError, OSError, RuntimeError) as exc:
            raise AdapterError("ALFWorld evidence or simulator replay failed", fatal=True) from exc
        record = dict(identity=expected, episode=result["result_artifacts"]["alfworld_episode"], report=report)
        artifact = self.context.write_artifact("alfworld-replay.json", encode(record))
        return dict(scores=dict(success=int(report["won"])), artifacts=[artifact])
