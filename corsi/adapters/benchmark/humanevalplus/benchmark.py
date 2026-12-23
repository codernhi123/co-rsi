"""Native HumanEval+ Recipe adapter. Hidden tests never become Target input."""

from pathlib import Path

from corsi.adapters.benchmark.judge.checks import digest, encode
from corsi.contracts.benchmark import AdapterError, Task, metric, prepared_benchmark
from corsi.substrate.configuration import fields, text
from corsi.substrate.json_io import load_json_strict

from .official import ScoringError, evaluate_solution, image_identity, runner_digest


class HumanEvalPlus:
    metering = "none"
    no_model = True
    accepts_text_answer = True
    retry_safe = False
    grading_timeout = 180
    grader_id = "humanevalplus:evalplus-0.3.1:v1"
    descriptions = (
        ("correct", "All original and enhanced tests pass"),
        ("base_pass", "All original HumanEval tests pass"),
        ("plus_pass", "All enhanced HumanEval+ tests pass"),
    )
    metrics = {key: metric(key, description, failure_score=0) for key, description in descriptions}

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        value = fields(config, {"split": "val", "task_splits": None}, required=("dataset", "task_ids", "image"))
        value["dataset"] = str((Path(base_dir) / text(value["dataset"], "dataset")).resolve())
        text(value["image"], "image")
        if value["split"] not in {"train", "val", "test"}:
            raise ValueError("Invalid split")
        ids = value["task_ids"]
        if not isinstance(ids, list) or not ids:
            raise ValueError("Explicit unique task IDs required")
        if any(not isinstance(x, str) or not x for x in ids) or len(set(ids)) != len(ids):
            raise ValueError("Explicit unique task IDs required")
        splits = value["task_splits"]
        if splits is not None:
            if (
                not isinstance(splits, dict)
                or set(splits) != set(ids)
                or any(v not in {"train", "val", "test"} for v in splits.values())
            ):
                raise ValueError("task_splits must assign exactly every selected task to train/val/test")
        return value

    @classmethod
    def input_resources(cls, config):
        return [dict(field="dataset", path=config["dataset"], kind="file")]

    @classmethod
    def prepare(cls, config, context):
        records = {}
        for line in Path(config["dataset"]).read_text().splitlines():
            row = load_json_strict(line)
            if row["task_id"] in records:
                raise ValueError("Duplicate dataset task")
            records[row["task_id"]] = row
        selected, tasks = {}, []
        for task_id in config["task_ids"]:
            row = records.get(task_id)
            if row is None:
                raise KeyError(task_id)
            for key in ("prompt", "entry_point", "canonical_solution"):
                text(row[key], key)
            for key in ("base_input", "plus_input"):
                if not isinstance(row.get(key), list) or not row[key]:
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
        reference = context.write_json("private/humanevalplus.json", selected)
        grading = dict(dataset=reference, image=image_identity(config["image"]), runner_sha256=runner_digest())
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
            raise ValueError("HumanEval+ grading conditions changed")
        if g["dataset"] not in prepared["private_artifacts"] or c["runtime_id"] != digest(g):
            raise ValueError("HumanEval+ grading conditions changed")
        if g["runner_sha256"] != runner_digest():
            raise ValueError("HumanEval+ grading conditions changed")
        return cls(context, g)

    def __init__(self, context, grading):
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
            outcome = evaluate_solution(record["row"], result["answer"], image=self.grading["image"], timeout=timeout)
        except (ValueError, KeyError, OSError, ScoringError) as exc:
            raise AdapterError("HumanEval+ evaluation failed: " + str(exc), fatal=True) from exc
        report = dict(
            outcome,
            grading_id=digest(self.grading),
            context={k: result.get(k) for k in ("snapshot_id", "task_id", "content_id", "repetition")},
        )
        ref = self.context.write_artifact(
            f"humanevalplus/{digest([task.task_id, task.repetition])}.json", encode(report).encode()
        )
        return dict(scores=outcome["scores"], artifacts=[ref])
