"""MBPP function synthesis. Private tests run only in the isolated grader."""

import json
from pathlib import Path

from corsi.adapters.benchmark.mbpp import data, grader
from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.contracts.benchmark import AdapterError, Task, accuracy, metric, prepared_benchmark
from corsi.substrate.configuration import fields, text
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.process.supervision import ExecutionUncertain


def _safe_error_detail(exc: BaseException) -> str:
    if isinstance(exc, json.JSONDecodeError):
        return f"JSONDecodeError: {exc.msg}"
    if isinstance(exc, OSError):
        return exc.strerror or type(exc).__name__
    if isinstance(exc, (KeyError, UnicodeError)):
        return type(exc).__name__
    detail = " ".join(str(exc).splitlines()).strip()
    return detail[:200] if detail else type(exc).__name__


class MBPP:
    metering = "none"
    no_model = True
    accepts_text_answer = True
    retry_safe = False
    grading_timeout = 60
    grader_id = "mbpp:private-tests-v2"
    metrics = {
        "correct": dict(accuracy("All three tests passed"), zero_is_failure=True),
        "tokens": metric(
            "Tokens", "Execution token usage", failure_score=0, unit="token",
            direction="minimize", source="observed_execution_tokens", format="integer",
        ),
    }

    @staticmethod
    def resolve_config(config, *, base_dir):
        result = fields(config, {}, required=("manifest",))
        manifest = text(result.get("manifest"), "manifest")
        return dict(manifest=str((Path(base_dir) / manifest).resolve()))

    @staticmethod
    def input_resources(config):
        return [dict(field="manifest", path=config.get("manifest", ""), kind="file")]

    @classmethod
    def implementation_dependencies(cls, config):
        return (data.verified_splits, grader.grade_code)

    @classmethod
    def prepare(cls, config, context):
        manifest, splits = data.verified_splits(config.get("manifest"))
        tasks, answers = [], {}
        for role in ("train", "val", "test"):
            rows = splits.get(role)
            if not isinstance(rows, list):
                raise ValueError("MBPP split rows must be a list")
            for row in rows:
                public = dict(prompt=row.get("prompt"))
                task = Task(row.get("task_id"), digest(encode(public)), role, public)
                tasks.append(task.to_record())
                answers[task.task_id] = dict(content_id=task.content_id, split=role, tests=row.get("reference"))
        runtime = grader.runtime()
        private = context.write_json("private/mbpp-tests.json", answers)
        provenance = context.write_json("private/mbpp-provenance.json", manifest)
        return prepared_benchmark(
            tasks=tasks, public_artifacts=[], private_artifacts=[private, provenance], grader_id=cls.grader_id,
            runtime_id=digest(encode([tasks, private, provenance, runtime])),
            metrics=cls.metrics, primary_metric="correct",
            execution={}, grading=dict(answers=private, runtime=runtime),
        )

    @classmethod
    def create(cls, prepared, context):
        conditions = prepared.get("conditions", {})
        answers = conditions.get("grading", {}).get("answers")
        if conditions.get("grader_id") != cls.grader_id or answers not in prepared.get("private_artifacts", []):
            raise ValueError("MBPP grading conditions changed")
        if conditions.get("grading", {}).get("runtime") != grader.runtime():
            raise ValueError("MBPP grading runtime changed")
        return cls(context, answers)

    def __init__(self, context, answers):
        self.context = context
        self.answers = answers

    def grade(self, task, result, *, timeout):
        if (
            not isinstance(result, dict)
            or result.get("status") != "completed"
            or not isinstance(result.get("answer"), str)
        ):
            raise AdapterError("MBPP requires completed text output", fatal=True)
        try:
            raw = self.context.read_artifact(self.answers)
            if digest(raw) != self.answers.get("sha256"):
                raise ValueError("Invalid tests")
            payload = load_json_strict(raw)
            item = payload.get(task.task_id) if isinstance(payload, dict) else None
            if (
                not isinstance(item, dict)
                or item.get("split") != task.split
                or item.get("content_id") != task.content_id
            ):
                raise ValueError("Invalid task")
            tests = item.get("tests")
        except (KeyError, TypeError, ValueError, OSError) as exc:
            raise AdapterError(f"MBPP test artifact unavailable: {_safe_error_detail(exc)}", fatal=True) from exc
        try:
            passed = grader.grade_code(result.get("answer", ""), tests, timeout=timeout)
        except ExecutionUncertain:
            raise
        except (KeyError, TypeError, ValueError, OSError, RuntimeError) as exc:
            raise AdapterError(f"MBPP isolated grader unavailable: {_safe_error_detail(exc)}", fatal=True) from exc
        return dict(scores=dict(correct=int(passed)), artifacts=[])
