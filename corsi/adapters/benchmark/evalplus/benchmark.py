"""Shared task preparation, runner snapshots and evidence for EvalPlus."""

import hashlib
from abc import ABC, abstractmethod

from corsi.adapters.benchmark.judge.checks import digest, encode
from corsi.contracts.benchmark import AdapterError, Task, prepared_benchmark
from corsi.substrate.configuration import text
from corsi.substrate.json_io import load_json_strict

from .official import ScoringError, image_identity


class EvalPlusBenchmark(ABC):
    namespace: str
    label: str
    grader_id: str
    metrics: dict
    empty_plus_id = None
    metering = "none"
    no_model = True
    accepts_text_answer = True
    retry_safe = False
    grading_timeout = 180

    @classmethod
    @abstractmethod
    def read_records(cls, config):
        """Return private records and selected task IDs in evaluation order."""

    @staticmethod
    @abstractmethod
    def runner_source():
        """Return the exact bytes to mount in each container."""

    @staticmethod
    @abstractmethod
    def evaluate(row, solution, *, runner_bytes, image, timeout):
        """Apply the dataset's input conversion and scoring rules."""

    @classmethod
    def kernel_digest(cls):
        return hashlib.sha256(cls.runner_source()).hexdigest()

    def evaluate_prepared(self, row, solution, **kwargs):
        return self.evaluate(row, solution, runner_bytes=self.runner_bytes, **kwargs)

    @classmethod
    def input_resources(cls, config):
        return [dict(field="dataset", path=config["dataset"], kind="file")]

    @classmethod
    def prepare(cls, config, context):
        records, ids = cls.read_records(config)
        selected, tasks = {}, []
        for task_id in ids:
            row = records.get(task_id)
            if row is None:
                raise KeyError(task_id)
            for key in ("prompt", "entry_point", "canonical_solution"):
                text(row[key], key)
            for key in ("base_input", "plus_input"):
                if not isinstance(row.get(key), list) or (
                    not row[key] and not (key == "plus_input" and task_id == cls.empty_plus_id)
                ):
                    raise ValueError("Both native test suites are required")
            public = dict(
                prompt=row["prompt"],
                entry_point=row["entry_point"],
                answer_format="Complete Python source, without Markdown fences",
            )
            split = config["task_splits"][task_id] if config.get("task_splits") is not None else config["split"]
            task = Task(task_id, digest(public), split, public)
            tasks.append(task.to_record())
            selected[task_id] = dict(row=row, content_id=task.content_id, split=task.split)
        reference = context.write_json(f"private/{cls.namespace}.json", selected)
        grading = dict(dataset=reference, image=image_identity(config["image"]), runner_sha256=cls.kernel_digest())
        return prepared_benchmark(
            tasks=tasks,
            public_artifacts=[],
            private_artifacts=[reference],
            grader_id=cls.grader_id,
            runtime_id=digest(grading),
            metrics=cls.metrics,
            primary_metric="correct",
            execution={},
            grading=grading,
        )

    @classmethod
    def create(cls, prepared, context):
        c = prepared["conditions"]
        g = c["grading"]
        if c["grader_id"] != cls.grader_id or c["metrics"] != cls.metrics:
            raise ValueError(f"{cls.label} grading conditions changed")
        if g["dataset"] not in prepared["private_artifacts"] or c["runtime_id"] != digest(g):
            raise ValueError(f"{cls.label} grading conditions changed")
        return cls(context, g)

    def __init__(self, context, grading):
        self.runner_bytes = self.runner_source()
        if hashlib.sha256(self.runner_bytes).hexdigest() != grading["runner_sha256"]:
            raise ValueError(f"{self.label} grading conditions changed")
        self.context, self.grading = context, grading

    def grade(self, task, result, *, timeout):
        try:
            record = load_json_strict(self.context.read_artifact(self.grading["dataset"]))[task.task_id]
            if record["content_id"] != task.content_id or record["split"] != task.split:
                raise ValueError("Task identity mismatch")
            if tuple(result.get(k) for k in ("task_id", "content_id", "repetition")) != (
                task.task_id,
                task.content_id,
                task.repetition,
            ):
                raise ValueError("Execution identity mismatch")
            if result.get("status") != "completed" or not isinstance(result.get("answer"), str):
                raise ValueError("Completed source answer required")
            outcome = self.evaluate_prepared(
                record["row"], result["answer"], image=self.grading["image"], timeout=timeout
            )
        except (ValueError, KeyError, OSError, ScoringError) as exc:
            raise AdapterError(f"{self.label} evaluation failed: " + str(exc), fatal=True) from exc
        report = dict(
            outcome,
            grading_id=digest(self.grading),
            context={k: result.get(k) for k in ("snapshot_id", "task_id", "content_id", "repetition")},
        )
        ref = self.context.write_artifact(
            f"{self.namespace}/{digest([task.task_id, task.repetition])}.json", encode(report).encode()
        )
        return dict(scores=outcome["scores"], artifacts=[ref])
