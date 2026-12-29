# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Replay frozen WorkBuddy submissions without running a Target."""

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from corsi.adapters.benchmark.binding import create_instance, resolve_type
from corsi.adapters.benchmark.judge.checks import strict_json
from corsi.adapters.benchmark.judge.quality import diagnose
from corsi.contracts.benchmark import Task
from corsi.substrate.preparation import PreparationContext, ScoringContext


@contextmanager
def execution_scope(execution):
    name = "CORSI_EXECUTION_ID"
    previous = os.environ.get(name)
    os.environ[name] = execution
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = previous


def stage(directory, root, sha):
    path = directory / sha
    if path.is_symlink() or not path.is_file():
        raise ValueError("Expected a regular submission file")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != sha:
        raise ValueError("Changed Office submission")
    (root / "target-outputs" / sha).write_bytes(data)


def replay(reference, rows, *, base_dir, directory):
    """Validate a frozen manifest before making calls. Fail the batch on grading errors."""
    if reference.get("use") not in ("workbuddy_rule", "workbuddy"):
        raise ValueError("Select an Office benchmark")
    cls = resolve_type(reference)
    config = cls.resolve_config(reference["config"], base_dir=base_dir)
    rows = list(rows)
    observations = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("candidate_id"), str):
            raise ValueError("Expected an Office candidate")
        if row.get("task_id") not in config["tasks"]:
            raise ValueError("Unselected Office task")
        item = dict(task_id=row["task_id"], candidate_id=row["candidate_id"])
        if row.get("missing") is True and set(row) == {*item, "missing"}:
            item.update(status="missing")
        elif (set(row) == {*item, "sha256", "reward"} and isinstance(row.get("sha256"), str)
              and re.fullmatch("[a-f0-9]{64}", row["sha256"])):
            item.update(status="graded", reference=0, reward=row["reward"])
        else:
            raise ValueError("Expected missing=true or a submission digest and reward")
        observations.append(item)
    if not observations:
        raise ValueError("Empty Office replay manifest")
    diagnose(observations)
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        (root / "target-outputs").mkdir()
        for sha in {r["sha256"] for r in rows if "sha256" in r}:
            stage(directory, root, sha)
        return grade_rows(cls, config, root, rows, observations)


def grade_rows(cls, config, root, rows, observations):
    prepared = cls.prepare(config, PreparationContext(root, "office", "prepare", None))
    context = ScoringContext(prepared, config, directory=root, run_id="office", root_id="replay")
    tasks = {task["task_id"]: Task(**task) for task in prepared["tasks"]}
    instance = create_instance(cls, prepared, context)
    for index, (row, item) in enumerate(zip(rows, observations, strict=True)):
        task = tasks[row["task_id"]]
        artifacts = {}
        if item["status"] == "graded":
            artifacts["deliverable"] = dict(sha256=row["sha256"], path="target-outputs/" + row["sha256"])
        result = dict(task_id=task.task_id, content_id=task.content_id, repetition=task.repetition,
                      status="completed", artifacts=list(artifacts.values()), result_artifacts=artifacts)
        with execution_scope(f"office-{index}"):
            facts = instance.grade(task, result, timeout=cls.grading_timeout)
        if artifacts:
            item["reference"] = facts["scores"]["reward"]
        item.update(scores=facts["scores"], token_usage=facts.get("token_usage"))
    return observations


def write_jsonl(stream, observations):
    """Write a UTF-8 JSON object per line for the paired diagnostics CLI."""
    for item in observations:
        stream.write(json.dumps(item, allow_nan=False, ensure_ascii=False) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("directory", type=Path, help="Trusted local files named by lowercase SHA-256")
    args = parser.parse_args()
    reference = strict_json(args.config.read_text(encoding="utf-8"))
    rows = [strict_json(line) for line in args.manifest.read_text(encoding="utf-8").splitlines() if line.strip()]
    observations = replay(reference, rows, base_dir=args.config.parent, directory=args.directory)
    write_jsonl(sys.stdout, observations)


if __name__ == "__main__":
    main()
