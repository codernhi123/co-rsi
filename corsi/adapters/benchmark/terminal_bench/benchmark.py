# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pinned Terminal-Bench 2.0 tasks scored from trusted Harbor artifacts."""

import re
from pathlib import Path

from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.contracts.benchmark import AdapterError, Task, metric, prepared_benchmark
from corsi.substrate.configuration import fields, text
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.storage._archive_storage import read_regular

DATASET = "terminal-bench@2.0"
GRADER = "terminal-bench-2:harbor-verifier:v1"
SHA = re.compile(r"[0-9a-f]{40}\Z")
TASK_ID = re.compile(r"[a-z0-9][a-z0-9-]*\Z")


def binary_reward(raw):
    """Accept the official verifier's reward.txt or reward.json bytes."""
    value = raw.strip()
    if value in (b"0", b"1"):
        return float(int(value))
    try:
        parsed = load_json_strict(raw)
    except ValueError as exc:
        raise ValueError("Invalid Harbor reward file") from exc
    score = parsed.get("reward") if isinstance(parsed, dict) and set(parsed) == {"reward"} else None
    if type(score) not in (int, float) or score not in (0, 1):
        raise ValueError("Terminal-Bench 2.0 reward must be binary")
    return float(score)


class TerminalBench2:
    metering = "none"
    no_model = True
    retry_safe = False
    grading_timeout = 10
    grader_id = GRADER
    metrics = {
        "resolved": dict(
            metric("Resolved", "Official Harbor verifier resolution rate", failure_score=0),
            zero_is_failure=True,
        ),
        "tokens": metric("Observed tokens", "Known Target token usage", failure_score=0,
                         unit="token", direction="minimize", source="observed_execution_tokens",
                         format="integer", visibility="detail"),
    }

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        options = fields(config, {}, required=("manifest",))
        return {"manifest": str((Path(base_dir) / Path(text(options["manifest"], "manifest"))).resolve())}

    @staticmethod
    def input_resources(config):
        return [dict(field="manifest", path=config["manifest"], kind="file")]

    @classmethod
    def prepare(cls, config, context):
        path = Path(config["manifest"])
        data = load_json_strict(read_regular(path.parent, path.name))
        if not isinstance(data, dict) or set(data) not in (
            {"dataset", "revision", "tasks"},
            {"dataset", "source_kind", "revision", "tasks"},
        ):
            raise ValueError("Terminal-Bench manifest requires dataset, revision and tasks")
        source_kind = data.get("source_kind")
        if source_kind is not None and source_kind not in ("upstream-git", "hf-mirror"):
            raise ValueError("Invalid Terminal-Bench source kind")
        revision = data["revision"]
        if data["dataset"] != DATASET or not isinstance(revision, str) or not SHA.fullmatch(revision):
            raise ValueError("Terminal-Bench 2.0 requires a pinned source revision")
        if not isinstance(data["tasks"], list) or not data["tasks"]:
            raise ValueError("Terminal-Bench tasks must be nonempty")
        tasks, references = [], {}
        for row in data["tasks"]:
            if not isinstance(row, dict) or set(row) != {"task_id", "split", "instruction"}:
                raise ValueError("Invalid Terminal-Bench task entry")
            task_id, split = row["task_id"], row["split"]
            if not isinstance(task_id, str) or not TASK_ID.fullmatch(task_id) or task_id in references:
                raise ValueError("Invalid or duplicate Terminal-Bench task ID")
            if not isinstance(split, str) or split not in ("train", "val", "test"):
                raise ValueError("Invalid Terminal-Bench split")
            instruction = text(row["instruction"], "instruction")
            identity = [DATASET, revision, task_id, instruction]
            if source_kind is not None:
                identity.insert(1, source_kind)
            content_id = digest(encode(identity))
            tasks.append(Task(task_id, content_id, split, {"prompt": instruction}).to_record())
            references[task_id] = {"content_id": content_id, "split": split}
        private = context.write_json("private/terminal-bench-2-tasks.json", references)
        grading = {"dataset": DATASET, "revision": revision, "tasks": private}
        execution = {"dataset": DATASET, "revision": revision, "grader_id": cls.grader_id}
        if source_kind is not None:
            grading["source_kind"] = source_kind
            execution["source_kind"] = source_kind
        runtime_identity = [cls.grader_id, revision, tasks, private["sha256"]]
        if source_kind is not None:
            runtime_identity.insert(1, source_kind)
        return prepared_benchmark(
            tasks=tasks, private_artifacts=[private], public_artifacts=[], grader_id=cls.grader_id,
            runtime_id=digest(encode(runtime_identity)),
            metrics=cls.metrics, primary_metric="resolved", execution=execution,
            grading=grading,
        )

    @classmethod
    def create(cls, prepared, context):
        conditions = prepared["conditions"]
        grading = conditions["grading"]
        if (
            conditions["grader_id"] != cls.grader_id
            or conditions["metrics"] != cls.metrics
            or grading["dataset"] != DATASET
        ):
            raise ValueError("Terminal-Bench grading conditions changed")
        revision = grading["revision"]
        if not isinstance(revision, str) or not SHA.fullmatch(revision):
            raise ValueError("Terminal-Bench grading conditions changed")
        reference = grading["tasks"]
        source_kind = grading.get("source_kind")
        if reference not in prepared["private_artifacts"] or source_kind not in (None, "upstream-git", "hf-mirror"):
            raise ValueError("Terminal-Bench grading conditions changed")
        return cls(context, reference, revision, source_kind)

    def __init__(self, context, reference, revision, source_kind=None):
        self.context, self.reference, self.revision, self.source_kind = context, reference, revision, source_kind

    def grade(self, task, result, *, timeout):
        try:
            references = load_json_strict(self.context.read_artifact(self.reference))
        except (OSError, ValueError) as exc:
            raise AdapterError("Terminal-Bench task artifact changed", fatal=True) from exc
        if references.get(task.task_id) != {"content_id": task.content_id, "split": task.split}:
            raise AdapterError("Terminal-Bench task identity mismatch", fatal=True)
        if result.get("status") != "completed" or any(
            result.get(key) != getattr(task, key) for key in ("task_id", "content_id", "repetition")
        ):
            raise AdapterError("Terminal-Bench execution identity mismatch", fatal=True)
        try:
            receipt = load_json_strict(self.context.read_execution_artifact(result, "harbor_receipt"))
            reward = self.context.read_execution_artifact(result, "harbor_reward")
        except (OSError, KeyError, ValueError) as exc:
            raise AdapterError("Missing or invalid Harbor execution artifacts", fatal=True) from exc
        expected = dict(dataset=DATASET, revision=self.revision, task_id=task.task_id,
                        content_id=task.content_id, repetition=task.repetition,
                        snapshot_id=result.get("snapshot_id"), status="completed")
        if self.source_kind is not None:
            expected["source_kind"] = self.source_kind
        if receipt != expected:
            raise AdapterError("Harbor trial receipt identity mismatch", fatal=True)
        try:
            score = binary_reward(reward)
        except ValueError as exc:
            raise AdapterError(str(exc), fatal=True) from exc
        return {"scores": {"resolved": score}, "artifacts": []}
