# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Sierra τ³ base tasks and trusted single-trial grading."""

from pathlib import Path

from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.adapters.benchmark.tau_bench.catalog import DOMAINS, REVISION, WORKFLOW, catalog
from corsi.contracts.benchmark import AdapterError, Task, metric, prepared_benchmark
from corsi.substrate.configuration import fields, text
from corsi.substrate.json_io import load_json_strict

GRADER = "tau3:v1.0.1:all:base:v2"
DEFAULT_JUDGE = "gpt-4.1-2025-04-14"


def runtime_identity(ref, judge_model):
    return digest(encode([GRADER, ref.get("sha256"), judge_model]))


def identity(task, snapshot_id, judge_model):
    return dict(task_id=task.task_id, content_id=task.content_id, repetition=task.repetition,
                snapshot_id=snapshot_id, seed=task.seed, split=task.split, revision=REVISION, judge_model=judge_model)


def reward(value):
    if type(value) not in (int, float) or not 0 <= value <= 1:
        raise AdapterError("Invalid tau reward", fatal=True)
    return float(value)


class TauBench:
    # Sierra ALL, including its NL judge, runs inside the target and is billed
    # in target usage. This grade method only validates the resulting receipt.
    metering = "none"
    no_model = True
    retry_safe = False
    grading_timeout = 10
    grader_id = GRADER
    metrics = {"reward": dict(metric("Reward", "Mean Sierra ALL reward per trial", failure_score=0),
                              zero_is_failure=True)}

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        options = fields(config, {"domains": list(DOMAINS), "mode": "text", "judge_model": DEFAULT_JUDGE},
                         required=("root",))
        text(options.get("judge_model"), "judge_model")
        domains = options.get("domains")
        if not isinstance(domains, list) or not domains or any(d not in (*DOMAINS, WORKFLOW) for d in domains):
            raise ValueError("Expected nonempty tau base domains")
        if len(set(domains)) != len(domains) or {"telecom", WORKFLOW}.issubset(domains):
            raise ValueError("Duplicate tau task pool")
        if options.get("mode") not in ("text", "voice"):
            raise ValueError("Unknown tau mode")
        options["root"] = str((Path(base_dir) / text(options.get("root"), "root")).resolve())
        return options

    @staticmethod
    def input_resources(config):
        return [dict(field="root", path=config.get("root"), kind="directory")]

    @classmethod
    def prepare(cls, config, context):
        options = cls.resolve_config(config, base_dir=Path.cwd())
        execution = dict(grader_id=GRADER, revision=REVISION, **options)
        tasks, index = [], {}
        for domain in options.get("domains"):
            public = {"domain": domain, "mode": options.get("mode")}
            for key, split, _ in catalog(options.get("root"), domain):
                content = digest(encode([GRADER, REVISION, public, key, split]))
                tasks.append(Task(key, content, split, public))
                index[key] = [content, split, public]
        ref = context.write_json("private/tau-base.json", index)
        return prepared_benchmark(
            tasks=tasks, private_artifacts=[ref], public_artifacts=[], grader_id=GRADER,
            runtime_id=runtime_identity(ref, options.get("judge_model")), metrics=cls.metrics,
            execution=execution, grading={"revision": REVISION, "index": ref},
        )

    @classmethod
    def create(cls, prepared, context):
        conditions = prepared.get("conditions")
        grading = conditions.get("grading")
        if conditions.get("grader_id") != GRADER or conditions.get("metrics") != cls.metrics:
            raise ValueError("Changed tau grading conditions")
        if grading.get("revision") != REVISION or grading.get("index") not in prepared.get("private_artifacts"):
            raise ValueError("Changed tau source")
        judge = text(conditions["execution"].get("judge_model"), "judge_model")
        if conditions.get("runtime_id") != runtime_identity(grading["index"], judge):
            raise ValueError("Changed tau runtime identity")
        return cls(context, grading["index"], judge)

    def __init__(self, context, ref, judge_model):
        self.judge_model = judge_model
        self.context = context
        self.ref = ref

    def grade(self, task, result, *, timeout):
        try:
            index = load_json_strict(self.context.read_artifact(self.ref))
            trial = load_json_strict(self.context.read_execution_artifact(result, "tau_trial"))
        except (OSError, ValueError, KeyError) as exc:
            raise AdapterError("Invalid tau artifacts", fatal=True) from exc
        if not isinstance(index, dict):
            raise AdapterError("Invalid tau index", fatal=True)
        if index.get(task.task_id) != [task.content_id, task.split, task.public_input]:
            raise AdapterError("Changed tau task", fatal=True)
        if result.get("status") != "completed" or not result.get("snapshot_id"):
            raise AdapterError("Incomplete tau trial", fatal=True)
        expected = identity(task, result.get("snapshot_id"), self.judge_model)
        if any(result.get(k) != expected.get(k) for k in ("task_id", "content_id", "repetition")):
            raise AdapterError("Wrong tau execution", fatal=True)
        if not isinstance(trial, dict) or trial.get("identity") != expected:
            raise AdapterError("Wrong tau receipt", fatal=True)
        return {"scores": {"reward": reward(trial.get("reward"))}, "artifacts": []}
