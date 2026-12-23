# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prepare and score user-supplied triviaqa tasks."""

import string
import unicodedata
from collections import Counter
from pathlib import Path

from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.adapters.benchmark.triviaqa.data import SCORING, verify_local_dataset
from corsi.contracts.benchmark import AdapterError, Task, metric, prepared_benchmark
from corsi.substrate.configuration import fields, text
from corsi.substrate.json_io import load_json_strict


def _normalize(value):
    value = unicodedata.normalize("NFKC", value).casefold()
    value = "".join(
        char for char in value if char not in string.punctuation and not unicodedata.category(char).startswith("P")
    )
    return " ".join(word for word in value.split() if word not in {"a", "an", "the"})


def _answer_metrics(prediction, answers):
    if not prediction.strip():
        return dict(exact_match=0.0, f1=0.0)
    predicted = _normalize(prediction)
    references = [_normalize(answer) for answer in answers]
    f1 = []
    for reference in references:
        p, r = predicted.split(), reference.split()
        overlap = sum((Counter(p) & Counter(r)).values())
        f1.append(float(p == r) if not p or not r else 2 * overlap / (len(p) + len(r)))
    return dict(exact_match=float(predicted in references), f1=max(f1))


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
            public = dict(prompt=row["prompt"])
            content_id = digest(encode(public))
            if row["task_id"] in references or row["group"] in groups or content_id in contents:
                raise ValueError("Duplicate task ID, family or content across benchmark splits")
            groups.add(row["group"])
            contents.add(content_id)
            task = Task(row["task_id"], content_id, split, public)
            tasks.append(task.to_record())
            references[task.task_id] = dict(
                content_id=content_id,
                split=split,
                expected=row["expected"],
                grading=grading,
            )
    return tasks, references


def _answer_aliases(expected):
    aliases = load_json_strict(expected)
    if (
        not isinstance(aliases, list)
        or not aliases
        or any(not isinstance(alias, str) or not alias.strip() for alias in aliases)
    ):
        raise ValueError("Invalid private QA aliases")
    return aliases


class TriviaQA:
    metering = "none"
    no_model = True
    accepts_text_answer = True
    retry_safe = True
    grading_timeout = 10
    dataset = "triviaqa"
    scoring = SCORING
    grading_modes = (scoring,)
    grader_id = "triviaqa:mrqa-flashrsi-text-em-f1:v1"
    metrics = {
        "correct": dict(
            metric("Correct", "Correctness according to the selected answer protocol.", failure_score=0),
            zero_is_failure=True,
        ),
        "exact_match": dict(
            metric("Exact match", "Exact match after answer normalization.", failure_score=0, visibility="detail"),
            zero_is_failure=True,
        ),
        "f1": dict(
            metric("F1", "Best token overlap F1 against a reference answer.", failure_score=0),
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
    def implementation_dependencies(cls, config):
        return (verify_local_dataset, _answer_metrics)

    @staticmethod
    def resolve_config(config, *, base_dir):
        result = fields(config, {}, required=("manifest",))
        text(result["manifest"], "manifest")
        path = Path(result["manifest"])
        result["manifest"] = str((path if path.is_absolute() else Path(base_dir) / path).resolve())
        return result

    @staticmethod
    def input_resources(config):
        return [dict(field="manifest", path=config["manifest"], kind="file")]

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
    def prepare(cls, config, context):
        manifest, splits = verify_local_dataset(config["manifest"], cls.scoring)
        tasks, answers = _split_tasks(splits, cls.grading_modes)
        private = context.write_json("private/harness-answers.json", answers)
        runtime_id = digest(encode(dict(tasks=tasks, answers_sha256=private["sha256"])))
        provenance = context.write_json(f"private/{cls.dataset}-provenance.json", manifest)
        runtime_id = digest(encode(dict(prepared=runtime_id, provenance_sha256=provenance["sha256"])))
        private_artifacts = [private, provenance]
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
    def score_answer(cls, answer, expected, grading):
        if grading != cls.scoring:
            raise ValueError("Unexpected QA scoring protocol")
        aliases = _answer_aliases(expected)
        scores = _answer_metrics(answer, aliases)
        return dict(correct=scores["exact_match"], **scores)
