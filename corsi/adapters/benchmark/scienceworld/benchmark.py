# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Grade only the verified final state reached by replaying supervisor-recorded actions."""

import asyncio
import os
import re
import time

from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.contracts.benchmark import AdapterError, metric, observed_tokens, prepared_benchmark
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.process.supervision import ExecutionUncertain

from . import data, simulator
from .environment import EPISODE, ScienceWorldEnvironment, run_simulator

PROVIDER = "corsi.adapters.benchmark.scienceworld.environment:ScienceWorldEnvironment"


def _receipt(context, result, identity):
    raw = context.read_execution_artifact(result, EPISODE)
    if len(raw) > 1024 * 1024:
        raise ValueError("Oversized ScienceWorld receipt")
    receipt = load_json_strict(raw)
    fields = {"actions", "replay_sha256", "identity"}
    if not isinstance(receipt, dict) or set(receipt) not in (fields, fields | {"trace"}):
        raise ValueError("Invalid ScienceWorld receipt")
    if encode(receipt.get("identity")) != encode(identity):
        raise ValueError("Mismatched ScienceWorld receipt")
    sealed = receipt.get("replay_sha256")
    if not isinstance(sealed, str) or not re.fullmatch("[0-9a-f]{64}", sealed):
        raise ValueError("Missing ScienceWorld replay digest")
    trace = receipt.get("trace")
    if "trace" in receipt and (not isinstance(trace, str) or not re.fullmatch("[0-9a-f]{64}", trace)):
        raise ValueError("Invalid ScienceWorld trace digest")
    return simulator.validate_actions(receipt.get("actions")), sealed, trace


def _replay(python, request, timeout):
    deadline = os.environ.get("CORSI_EXECUTION_DEADLINE")
    if deadline:
        timeout = min(timeout, float(deadline) - time.time())
    # Reserve up to five seconds for ProcessRun cleanup and one for returning the receipt.
    budget = timeout - min(6, max(0, timeout) * 0.25)
    try:
        return asyncio.run(run_simulator(python, request, budget))
    except TimeoutError as exc:
        raise AdapterError("ScienceWorld simulator replay timed out", retryable=True) from exc


def _score(report, steps, sealed, trace):
    # Legacy receipts bind the verbatim trace. New ones also seal the state trace.
    for key in ("trace", "state_trace"):
        if not isinstance(report.get(key), str) or not re.fullmatch("[0-9a-f]{64}", report.get(key)):
            raise ValueError("Invalid ScienceWorld replay trace")
    bound = dict(report)
    if trace is None:
        bound.pop("state_trace")
    else:
        bound["trace"] = trace
    if simulator.replay_digest(bound) != sealed:
        raise ValueError("ScienceWorld replay diverged")
    if type(report.get("steps")) is not int or report.get("steps") != steps:
        raise ValueError("Invalid ScienceWorld replay length")
    raw = report.get("raw_score")
    if type(raw) is not int or not -100 <= raw <= 100:
        raise ValueError("Invalid ScienceWorld score")
    moves, done = report.get("moves"), report.get("done")
    if type(moves) is not int or moves < 0 or not isinstance(done, bool):
        raise ValueError("Missing ScienceWorld terminal state")
    terminal = raw < 0 or moves > simulator.LIMIT or steps == simulator.LIMIT
    if terminal and not done:
        raise ValueError("Inconsistent ScienceWorld terminal state")
    # Upstream examples/random_agent.py clips negative final scores when computing the mean.
    return max(0, raw)


class ScienceWorldBenchmark:
    task_kind = "interactive_env"
    metering = "none"
    no_model = True
    retry_safe = True
    grading_timeout = 60
    grader_id = "scienceworld:1.2.3:final-score-v1"
    metrics = {
        "score": metric(
            "ScienceWorld score", "Mean final episode points with negative scores clipped to zero",
            failure_score=0, unit="points", format="number",
        ),
        "tokens": observed_tokens(),
    }
    resolve_config = staticmethod(data.resolve_config)
    resolve_input_paths = staticmethod(data.resolve_input_paths)

    @staticmethod
    def input_resources(config):
        return [dict(field="scienceworld_python", path=config.get("scienceworld_python"), kind="file")]

    @staticmethod
    def implementation_dependencies(config):
        return data.selection, simulator.Episode, ScienceWorldEnvironment

    @classmethod
    def _prepared(cls, config, manifest, ref):
        tasks = [
            data.make_task(split, game)
            for split, games in manifest.get("members").items()
            for game in games
        ]
        execution = dict(
            workspace=dict(
                kind="interactive_env", provider=PROVIDER, config=dict(python=config.get("scienceworld_python")),
            ),
            result=dict(kind="env_artifacts", artifact_name=EPISODE),
        )
        return prepared_benchmark(
            tasks=tasks, public_artifacts=[], private_artifacts=[ref],
            grader_id=cls.grader_id, runtime_id=digest(encode(manifest)),
            metrics=cls.metrics, primary_metric="score", execution=execution,
            grading=dict(manifest=ref, protocol=data.PROTOCOL),
        )

    @classmethod
    def prepare(cls, config, context):
        timeout = 90 if context.deadline is None else min(90, context.deadline - time.time())
        catalog = asyncio.run(run_simulator(config.get("scienceworld_python"), dict(catalog=True), timeout))
        if encode(catalog) != encode(data.CATALOG):
            raise ValueError("Official ScienceWorld variation catalog changed")
        manifest = data.selection(config)
        ref = context.write_bytes("private/scienceworld.json", encode(manifest))
        return cls._prepared(config, manifest, ref)

    @classmethod
    def create(cls, prepared, context):
        private = prepared.get("private_artifacts")
        if not isinstance(private, list) or len(private) != 1:
            raise ValueError("Expected one private ScienceWorld manifest")
        config = cls.resolve_config(context.config, base_dir=None)
        manifest = data.selection(config)
        if context.read_artifact(private[0]) != encode(manifest):
            raise ValueError("ScienceWorld manifest changed")
        expected = cls._prepared(config, manifest, private[0])
        if "grading_metering" in prepared.get("conditions", {}):
            expected.get("conditions")["grading_metering"] = dict(mode="none", no_model=True)
        if encode(prepared) != encode(expected):
            raise ValueError("ScienceWorld tasks or grading conditions changed")
        return cls(context, expected.get("tasks"))

    def __init__(self, context, tasks):
        self.context = context
        self.tasks = {item.get("task_id"): item for item in tasks}

    def _game(self, task, result):
        record = self.tasks.get(task.task_id)
        if not record or task.content_id != record.get("content_id") or task.split != record.get("split"):
            raise ValueError("ScienceWorld task mismatch")
        if task.public_input != record.get("public_input") or encode(task.execution_input) != encode(
            record.get("execution_input")
        ):
            raise ValueError("ScienceWorld execution input mismatch")
        snapshot = result.get("snapshot_id")
        if not isinstance(snapshot, str) or not snapshot or type(result.get("repetition")) is not int:
            raise ValueError("Invalid ScienceWorld execution identity")
        if type(task.repetition) is not int or task.repetition < 0:
            raise ValueError("Invalid ScienceWorld repetition")
        identity = data.identity(task, snapshot)
        if any(result.get(key) != identity.get(key) for key in ("task_id", "content_id", "repetition")):
            raise ValueError("ScienceWorld execution mismatch")
        return record.get("execution_input").get("environment"), identity

    def grade(self, task, result, *, timeout):
        if result.get("status") != "completed":
            raise AdapterError("ScienceWorld execution did not complete")
        try:
            game, identity = self._game(task, result)
            actions, sealed, trace = _receipt(self.context, result, identity)
            request = dict(game=game, actions=actions)
            python = self.context.config.get("scienceworld_python")
            report = _replay(python, request, timeout)
            score = _score(report, len(actions), sealed, trace)
        except ExecutionUncertain:
            raise
        except (KeyError, TypeError, ValueError, OSError, RuntimeError) as exc:
            raise AdapterError("ScienceWorld evidence or simulator replay failed", fatal=True) from exc
        evidence = dict(identity=identity, episode=result.get("result_artifacts").get(EPISODE), replay=report)
        original = trace or report.get("trace")
        evidence.update(verbatim_match=original == report.get("trace"), original_trace=original)
        artifact = self.context.write_artifact("scienceworld-replay.json", encode(evidence))
        return dict(scores=dict(score=score), artifacts=[artifact])
