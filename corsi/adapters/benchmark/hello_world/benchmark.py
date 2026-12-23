# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""One embedded Test task for checking a fixed Harness installation."""

from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.contracts.benchmark import AdapterError, Task, metric, prepared_benchmark
from corsi.substrate.configuration import fields
from corsi.substrate.json_io import load_json_strict


class HelloWorld:
    metering = "none"
    no_model = True
    accepts_text_answer = True
    retry_safe = True
    grading_timeout = 10
    metrics = {
        "correct": dict(
            metric("Correct", "Correctness according to the selected answer protocol.", failure_score=0),
            zero_is_failure=True,
        ),
        "tokens": metric(
            "Tokens",
            "Known tokens observed during candidate execution.",
            failure_score=0,
            unit="token",
            direction="minimize",
            source="observed_execution_tokens",
            format="integer",
        ),
    }
    grader_id = "hello-world:exact-v1"

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        return fields(config, {})

    @classmethod
    def input_resources(cls, config):
        return []

    @classmethod
    def prepare(cls, config, context):
        public = {"prompt": "请仅输出 Hello World"}
        task = Task("hello-world", digest(encode(public)), "test", public)
        tasks = [task.to_record()]
        answers = {
            task.task_id: dict(
                content_id=task.content_id,
                split=task.split,
                expected="Hello World",
                grading="exact",
            )
        }
        private = context.write_json("private/hello-world-answer.json", answers)
        runtime_id = digest(encode(dict(tasks=tasks, answers_sha256=private["sha256"])))
        private_artifacts = [private]
        return prepared_benchmark(
            tasks=tasks,
            public_artifacts=[],
            private_artifacts=private_artifacts,
            grader_id=cls.grader_id,
            runtime_id=runtime_id,
            metrics=cls.metrics,
            primary_metric="correct",
            execution={},
            grading=dict(answers=private),
        )

    @classmethod
    def create(cls, prepared, context):
        conditions = prepared["conditions"]
        if conditions["grader_id"] != cls.grader_id:
            raise ValueError("Harness grading conditions changed")
        answers = conditions["grading"]["answers"]
        if answers not in prepared["private_artifacts"]:
            raise ValueError("Answers must be a declared private artifact")
        return cls(context, answers)

    def __init__(self, context, answers):
        self.context = context
        self.answers = answers

    def grade(self, task, result, *, timeout):
        try:
            references = load_json_strict(self.context.read_artifact(self.answers))
        except (OSError, ValueError) as exc:
            raise AdapterError(f"Private grading artifact changed or is invalid: {exc}", fatal=True) from exc
        reference = references.get(task.task_id)
        if reference is None or reference["content_id"] != task.content_id or reference["split"] != task.split:
            raise AdapterError("Grading task identity mismatch", fatal=True)
        answer = result.get("answer")
        if result["status"] != "completed" or not isinstance(answer, str):
            raise AdapterError("Text execution did not return a completed answer", fatal=True)
        scores = self.score_answer(answer, reference["expected"], reference["grading"])
        return dict(scores=scores, artifacts=[])

    @staticmethod
    def validate_sampling(config):
        if set(config) - {"counts", "seed"}:
            raise ValueError("Unknown Benchmark config keys")
        counts = config.get("counts")
        if counts is None:
            counts = {"test": 1}
        if counts not in ({"test": 1}, {"train": 0, "val": 0, "test": 1}) or any(
            type(value) is not int for value in counts.values()
        ):
            raise ValueError("Hello World requires exactly one Test task")
        config["counts"] = dict(train=0, val=0, test=1)
        config.setdefault("seed", 0)
        if type(config["seed"]) is not int:
            raise ValueError("Benchmark seed must be an integer")
        return True

    @staticmethod
    def experiment_config(config):
        return {}

    @staticmethod
    def score_answer(answer, expected, grading):
        return dict(correct=int(answer.strip() == expected))
