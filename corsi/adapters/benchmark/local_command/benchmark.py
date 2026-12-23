# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Local subprocess Benchmark delegating task preparation and grading to a frozen script."""

from __future__ import annotations

import asyncio
import json
import math
import os
import sys
import tempfile
import uuid
from pathlib import Path

from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.contracts.benchmark import AdapterError, Task, metric, prepared_benchmark
from corsi.substrate.configuration import ConfigurationError, fields, number, text
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.process.supervision import ProcessRun

_VALID_SPLITS = ("train", "val", "test")
_OUTPUT_LIMIT = 4 * 1024 * 1024


def _run_grader(
    argv: list[str],
    *,
    payload: bytes = b"",
    cwd: Path | None = None,
    timeout: float,
) -> tuple[bytes, bytes, dict]:
    process = ProcessRun()
    try:
        asyncio.run(
            process.execute(
                argv,
                payload,
                cwd=cwd,
                env=dict(os.environ, PYTHONIOENCODING="utf-8"),
                timeout=timeout,
                output_limit=_OUTPUT_LIMIT,
                fail_on_output_limit=True,
            )
        )
    except TimeoutError as exc:
        raise AdapterError(f"Local benchmark command timed out after {timeout}s", fatal=True) from exc
    return process.stdout, process.stderr, process.state


class LocalCommandBenchmark:
    """Delegate task listing and grading to a deterministic local Python script."""

    metering = "none"
    no_model = True
    retry_safe = True
    grading_timeout = 60
    grader_id = "local-command:v1"
    metrics = {
        "score": dict(
            metric("Score", "Primary score returned by the local benchmark command.", failure_score=0),
            zero_is_failure=True,
        ),
    }

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        options = fields(
            config,
            {
                "python": sys.executable,
                "args": [],
                "timeout": 30,
                "primary_metric": "score",
            },
            required=("script",),
        )
        raw_script = text(options["script"], "script")
        python_cmd = text(options["python"], "python")
        raw_args = options["args"]
        if not isinstance(raw_args, list):
            raise ConfigurationError("args", "Expected a list of string arguments")
        args = [text(item, "args") for item in raw_args]
        timeout_val = float(number(options["timeout"], "timeout"))
        primary_metric = text(options["primary_metric"], "primary_metric")
        resolved_script = str((Path(base_dir) / raw_script).resolve())
        return {
            "script": resolved_script,
            "python": python_cmd,
            "args": args,
            "timeout": timeout_val,
            "primary_metric": primary_metric,
        }

    @classmethod
    def input_resources(cls, config):
        return [dict(field="script", path=config["script"], kind="file")]

    @classmethod
    def prepare(cls, config, context):
        script_file = Path(config["script"])
        if not script_file.is_file():
            raise FileNotFoundError(f"Missing local benchmark script: {script_file}")
        script_bytes = script_file.read_bytes()
        script_artifact = context.write_bytes("private/local-command-grader.py", script_bytes)

        stdout, stderr, state = _run_grader(
            [config["python"], str(script_file), "prepare", *config["args"]],
            cwd=script_file.parent,
            timeout=float(config["timeout"]),
        )
        if state["returncode"] != 0:
            detail = stderr.decode("utf-8", errors="replace").strip() or f"exit code {state['returncode']}"
            raise ValueError(f"Local benchmark prepare failed: {detail}")
        try:
            payload = load_json_strict(stdout)
        except ValueError as exc:
            raise ValueError(f"Local benchmark prepare returned invalid JSON: {exc}") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("tasks"), list) or not payload["tasks"]:
            raise ValueError("Local benchmark prepare must output a nonempty 'tasks' list")

        tasks = []
        references = {}
        for item in payload["tasks"]:
            if not isinstance(item, dict):
                raise ValueError("Each prepared task must be a JSON object")
            task_id = text(item.get("task_id"), "task_id")
            split = item.get("split")
            if split not in _VALID_SPLITS:
                raise ValueError(f"Unsupported task split {split!r} for task {task_id!r}")
            public_input = item.get("public_input")
            if not isinstance(public_input, dict):
                raise ValueError(f"Task {task_id!r} requires dict 'public_input'")
            if task_id in references:
                raise ValueError(f"Duplicate task_id in prepare output: {task_id!r}")
            task = Task(task_id, digest(encode(public_input)), split, public_input)
            tasks.append(task.to_record())
            references[task_id] = {
                "content_id": task.content_id,
                "split": task.split,
                "reference": item.get("reference"),
            }

        refs_artifact = context.write_json("private/local-command-references.json", references)
        primary_metric = config["primary_metric"]
        metrics = dict(cls.metrics)
        if primary_metric not in metrics:
            metrics[primary_metric] = dict(
                metric(primary_metric, "Primary score returned by the local benchmark command.", failure_score=0),
                zero_is_failure=True,
            )
        runtime_id = digest(
            encode(
                {
                    "tasks": tasks,
                    "references_sha256": refs_artifact["sha256"],
                    "script_sha256": script_artifact["sha256"],
                    "args": config["args"],
                }
            )
        )
        return prepared_benchmark(
            tasks=tasks,
            public_artifacts=[],
            private_artifacts=[refs_artifact, script_artifact],
            grader_id=cls.grader_id,
            runtime_id=runtime_id,
            metrics=metrics,
            primary_metric=primary_metric,
            execution={},
            grading={
                "references": refs_artifact,
                "script": script_artifact,
                "python": config["python"],
                "args": list(config["args"]),
                "timeout": float(config["timeout"]),
                "primary_metric": primary_metric,
            },
        )

    @classmethod
    def create(cls, prepared, context):
        conditions = prepared["conditions"]
        if conditions["grader_id"] != cls.grader_id:
            raise ValueError("Harness grading conditions changed")
        grading = conditions["grading"]
        if (
            grading["references"] not in prepared["private_artifacts"]
            or grading["script"] not in prepared["private_artifacts"]
        ):
            raise ValueError("Local benchmark grading references must be declared private artifacts")
        return cls(context, grading)

    def __init__(self, context, grading):
        self.context = context
        self.references = grading["references"]
        self.script = grading["script"]
        self.python = grading["python"]
        self.args = list(grading["args"])
        self.timeout = float(grading["timeout"])
        self.primary_metric = grading["primary_metric"]

    def grade(self, task, result, *, timeout):
        try:
            references = load_json_strict(self.context.read_artifact(self.references))
            script_bytes = self.context.read_artifact(self.script)
        except (OSError, ValueError) as exc:
            raise AdapterError(f"Private grading artifact changed or is invalid: {exc}", fatal=True) from exc

        reference = references.get(task.task_id)
        if (
            reference is None
            or reference["content_id"] != task.content_id
            or reference["split"] != task.split
        ):
            raise AdapterError("Grading task identity mismatch", fatal=True)

        grade_request = encode(
            {
                "task_id": task.task_id,
                "split": task.split,
                "public_input": task.public_input,
                "reference": reference.get("reference"),
                "result": {
                    "status": result.get("status"),
                    "output": result.get("payload", result.get("output")),
                },
            }
        )
        effective_timeout = min(float(timeout), self.timeout) if timeout is not None else self.timeout
        with tempfile.TemporaryDirectory(prefix="corsi-local-grader-") as tmp_dir:
            script_path = Path(tmp_dir) / "grader.py"
            script_path.write_bytes(script_bytes)
            stdout, stderr, state = _run_grader(
                [self.python, str(script_path), "grade", *self.args],
                payload=grade_request,
                cwd=Path(tmp_dir),
                timeout=effective_timeout,
            )
        if state["returncode"] != 0:
            detail = stderr.decode("utf-8", errors="replace").strip() or f"exit code {state['returncode']}"
            raise AdapterError(f"Local benchmark grader failed: {detail}", fatal=True)
        try:
            graded = load_json_strict(stdout)
        except ValueError as exc:
            raise AdapterError(f"Local benchmark grader returned invalid JSON: {exc}", fatal=True) from exc
        if not isinstance(graded, dict) or not isinstance(graded.get("scores"), dict):
            raise AdapterError("Local benchmark grader output must include a 'scores' object", fatal=True)

        scores: dict[str, float] = {}
        for key, raw_val in graded["scores"].items():
            if not isinstance(key, str) or type(raw_val) not in (int, float) or not math.isfinite(float(raw_val)):
                raise AdapterError(f"Invalid score value for metric {key!r}", fatal=True)
            scores[key] = float(raw_val)
        if self.primary_metric not in scores:
            raise AdapterError(f"Grader scores missing primary metric {self.primary_metric!r}", fatal=True)

        feedback = graded.get("feedback")
        artifacts = []
        if feedback is not None and not isinstance(feedback, str):
            feedback = json.dumps(feedback, ensure_ascii=False)
        evidence_payload = encode(
            {
                "task_id": task.task_id,
                "split": task.split,
                "scores": scores,
                "feedback": feedback or "",
            }
        )
        artifacts.append(
            self.context.write_artifact(
                f"local-command/{task.task_id}-{uuid.uuid4().hex[:8]}.json",
                evidence_payload,
            )
        )
        outcome: dict = {"scores": scores, "artifacts": artifacts}
        if task.split == "train" and feedback:
            outcome["public_feedback"] = {"message": feedback}
        return outcome
