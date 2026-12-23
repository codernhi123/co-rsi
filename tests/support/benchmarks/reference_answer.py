# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prepare tasks and grade outputs against private, integrity-checked answers.

This is a preparation/grading component, not an alternative evolution loop.
"""

import json
from dataclasses import asdict
from pathlib import Path

from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.contracts.benchmark import AdapterError, Task, metric, prepared_benchmark
from corsi.substrate.configuration import fields, text
from corsi.substrate.json_io import load_json_strict


def _read_splits(paths):
    return {
        split: [load_json_strict(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]
        for split, path in paths.items()
        if path is not None
    }


def _split_tasks(splits, grading_modes):
    tasks, references, groups, contents = [], {}, set(), set()
    for split in ("train", "val", "test"):
        if split not in splits:
            continue
        rows = splits[split]
        if not rows:
            raise ValueError("Benchmark splits must not be empty")
        for row in rows:
            if not isinstance(row, dict) or set(row) - {
                "task_id",
                "group",
                "prompt",
                "expected",
                "grading",
            }:
                raise ValueError("Invalid Harness task fields")
            for key in ("task_id", "group", "prompt"):
                text(row.get(key), key)
            grading = row.get("grading", "exact")
            if not isinstance(row.get("expected"), str) or grading not in grading_modes:
                raise ValueError("Invalid expected answer or grading mode")
            if grading == "json":
                load_json_strict(row["expected"])
            public = dict(prompt=row["prompt"])
            content_id = digest(encode(public))
            if row["task_id"] in references or row["group"] in groups or content_id in contents:
                raise ValueError("Duplicate task ID, family or content across benchmark splits")
            groups.add(row["group"])
            contents.add(content_id)
            task = Task(row["task_id"], content_id, split, public)
            tasks.append(asdict(task))
            references[task.task_id] = dict(
                content_id=content_id,
                split=split,
                expected=row["expected"],
                grading=grading,
            )
    return tasks, references


class ReferenceAnswerBenchmark:
    metering = "none"
    no_model = True
    accepts_text_answer = True
    grading_timeout = 10
    retry_safe = True
    grader_id = "harness-synthetic:exact-json-v1"
    grading_modes = ("exact", "json")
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

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        result = fields(config, {"test": None}, required=("train", "val"))
        for split in ("train", "val", "test"):
            value = result[split]
            if value is None and split == "test":
                continue
            text(value, split)
            path = Path(value)
            if not path.is_absolute():
                path = Path(base_dir) / path
            result[split] = str(path.resolve())
        return result

    @classmethod
    def input_resources(cls, config):
        return [
            dict(field=split, path=config[split], kind="file")
            for split in ("train", "val", "test")
            if config[split] is not None
        ]

    @classmethod
    def prepare(cls, config, context):
        tasks, answers = _split_tasks(_read_splits(config), cls.grading_modes)
        private = context.write_json("private/harness-answers.json", answers)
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

    @classmethod
    def score_answer(cls, answer, expected, grading):
        return dict(correct=int(cls.matches(answer, expected, grading)))

    @staticmethod
    def matches(answer, expected, grading):
        if grading == "json":
            try:
                return json.dumps(load_json_strict(answer), sort_keys=True) == json.dumps(
                    load_json_strict(expected), sort_keys=True
                )
            except (ValueError, TypeError):
                return False
        return answer.strip() == expected
