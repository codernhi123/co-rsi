# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Recipe adapter for one teacher-forced action per independent text task."""

from pathlib import Path

from corsi.adapters.benchmark.mind2web.tasks import prepare_steps
from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.contracts.benchmark import AdapterError, metric, prepared_benchmark
from corsi.substrate.configuration import ConfigurationError, fields, integer, text
from corsi.substrate.json_io import load_json_strict


def score(answer, reference):
    zero = dict(element_acc=0, op_f1=0.0, step_sr=0)
    if not reference["correct"]:
        return zero
    try:
        prediction = load_json_strict(answer)
    except (ValueError, RecursionError):
        return zero
    if not isinstance(prediction, dict) or set(prediction) - {"element", "op", "value"}:
        return zero
    element = prediction.get("element")
    if type(element) is not int or not 1 <= element <= reference["count"]:
        return zero
    hit = int(element in reference["correct"])
    op = prediction.get("op")
    value = prediction.get("value", "")
    if op not in ("CLICK", "TYPE", "SELECT") or not isinstance(value, str):
        return dict(zero, element_acc=hit)
    value = value.partition("\n")[0]
    predicted = set(f"{op} {value}".split())
    expected = set(reference["target"].split())
    f1 = 2 * len(predicted & expected) / (len(predicted) + len(expected))
    return dict(element_acc=hit, op_f1=f1, step_sr=int(hit and f1 == 1))


class Mind2Web:
    metering = "none"
    no_model = True
    accepts_text_answer = True
    retry_safe = True
    grading_timeout = 10
    grader_id = "mind2web:all-candidates-json-v1"
    metrics = {
        "step_sr": metric("Step SR", "Correct element and full operation F1.", failure_score=0),
        "element_acc": metric("Element accuracy", "Selected any positive candidate.", failure_score=0),
        "op_f1": metric("Operation F1", "Token-set F1 of the operation and value.", failure_score=0),
    }

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        options = fields(config, {"mode": "cross_task", "seed": 42}, required=("train",))
        integer(options["seed"], "seed")
        if options["mode"] not in ("cross_task", "cross_website", "cross_domain"):
            raise ConfigurationError("mode", "Expected cross_task, cross_website or cross_domain")
        path = Path(base_dir) / text(options["train"], "train")
        if path.name != "train.jsonl" or path.is_symlink():
            raise ConfigurationError("train", "Expected a local Mind2Web train.jsonl file")
        options["train"] = str(path.parent.resolve() / path.name)
        return options

    @classmethod
    def input_resources(cls, config):
        return [dict(field="train", path=config["train"], kind="file")]

    @classmethod
    def prepare(cls, config, context):
        tasks, answers, header = prepare_steps(config)
        private = context.write_json("private/mind2web-answers.json", answers)
        grading = dict(answers=private, source=header, mode=config["mode"], seed=config["seed"])
        return prepared_benchmark(
            tasks=tasks,
            public_artifacts=[],
            private_artifacts=[private],
            grader_id=cls.grader_id,
            runtime_id=digest(encode([tasks, grading])),
            metrics=cls.metrics,
            primary_metric="step_sr",
            execution={},
            grading=grading,
        )

    @classmethod
    def create(cls, prepared, context):
        conditions = prepared["conditions"]
        private = conditions["grading"]["answers"]
        if conditions["grader_id"] != cls.grader_id or private not in prepared["private_artifacts"]:
            raise ValueError("Invalid Mind2Web grading conditions")
        return cls(context, private)

    def __init__(self, context, private):
        self.context = context
        self.private = private

    def grade(self, task, result, *, timeout):
        try:
            references = load_json_strict(self.context.read_artifact(self.private))
            reference = references[task.task_id]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise AdapterError("Invalid Mind2Web grading artifact", fatal=True) from exc
        if (reference["content_id"], reference["split"]) != (task.content_id, task.split):
            raise AdapterError("Mind2Web task mismatch", fatal=True)
        if (result.get("task_id"), result.get("content_id"), result.get("repetition")) != (
            task.task_id, task.content_id, task.repetition
        ):
            raise AdapterError("Mind2Web execution mismatch", fatal=True)
        answer = result.get("answer", result.get("payload"))
        if result.get("status") != "completed" or not isinstance(answer, str):
            raise AdapterError("Expected a completed text prediction")
        return dict(scores=score(answer, reference), artifacts=[])
