# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""In-memory target, benchmark and evaluation factories shared by tests."""

from corsi.contracts.benchmark import AdapterError, Task
from corsi.kernel.evaluation.evaluator import Evaluator
from tests.support.benchmark import evaluation_prepared


class Target:
    metering = "external"
    execution_timeout = 2

    def __init__(self):
        self.calls = []

    def execute(self, snapshot_id, task, *, timeout):
        self.calls.append(task.task_id)
        return {"output": task.public_input, "elapsed": 0.1, "status": "completed"}


class Benchmark:
    grading_timeout = 2
    grader_id = "grader-v1"
    runtime_id = "runtime-v1"
    metrics = {
        "score": {
            "unit": "fraction",
            "direction": "maximize",
            "aggregation": "mean",
            "zero_is_failure": True,
        }
    }
    failure_scores = None

    def __init__(self, failures=0):
        self.failures = failures
        self.calls = 0

    @classmethod
    def create(cls, prepared, context):
        return cls(**context.config)

    def grade(self, task, output, *, timeout):
        self.calls += 1
        if self.calls <= self.failures:
            raise AdapterError("service unavailable", retryable=True)
        return dict(scores={"score": 0}, artifacts=[])


def setup(split="train", failures=0, save=None, *, benchmark=None):
    facts = []
    target, benchmark = Target(), benchmark if benchmark is not None else Benchmark(failures)
    tasks = tuple(Task(str(index), str(index), split, {"n": index}) for index in range(10))
    evaluator = Evaluator(
        tasks,
        target,
        benchmark,
        save or facts.append,
        prepared=evaluation_prepared(benchmark, tasks),
        sleep=lambda _: None,
    )
    return evaluator, target, benchmark, facts


def run(evaluator, **kwargs):
    return evaluator.evaluate(
        run_id="run",
        evaluation_id="eval",
        snapshot_id="snapshot",
        split=kwargs.pop("split", "train"),
        **kwargs,
    )
