"""Prepare immutable AutomationBench tasks and grade their final simulator state."""

import asyncio
import os
import re
import time
from pathlib import Path
from tempfile import gettempdir

from corsi.adapters.benchmarks.pinned_data import digest, encode
from corsi.contracts.benchmark import AdapterError, Task, metric, prepared_benchmark
from corsi.substrate.configuration import fields, text
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.process.supervision import ExecutionUncertain

from .process import ARTIFACT, PROVIDER, REVISION, run_sidecar

SPLITS = ("train", "val", "test")
TASK_ID = re.compile(r"(finance|hr|marketing|operations|sales|support|simple)\.[a-z0-9_]+")
GRADER = f"automationbench:{REVISION}:api:v1"
PRIMARY = "task_completed_correctly"


def members_by_split(members):
    if not isinstance(members, dict) or set(members) - set(SPLITS):
        raise ValueError("AutomationBench members must map train, val and test to task ID lists")
    normalized = {split: members.get(split, []) for split in SPLITS}
    if any(not isinstance(names, list) for names in normalized.values()):
        raise ValueError("AutomationBench split members must be task ID lists")
    names = [name for split_names in normalized.values() for name in split_names]
    if not names or any(not isinstance(name, str) or not TASK_ID.fullmatch(name) for name in names):
        raise ValueError("AutomationBench requires at least one valid domain.task ID")
    if len(names) != len(set(names)):
        raise ValueError("Duplicate AutomationBench task ID across splits")
    return normalized


def episode_identity(task, snapshot_id):
    return dict(
        snapshot_id=snapshot_id,
        task_id=task.task_id,
        content_id=task.content_id,
        repetition=task.repetition,
        split=task.split,
        grader_id=GRADER,
    )


def execution_config(python):
    return dict(
        workspace=dict(kind="interactive_env", provider=PROVIDER, config=dict(python=python)),
        result=dict(kind="env_artifacts", artifact_name=ARTIFACT),
    )


def validate_prompt(prompts):
    if not isinstance(prompts, list) or [message["role"] for message in prompts] != ["system", "user"]:
        raise ValueError("AutomationBench task must supply a system prompt and user request")
    for message in prompts:
        text(message["content"], "AutomationBench prompt")


class AutomationBench:
    """Evaluate the pinned Zapier simulator with its official assertion scorer."""

    metering = "none"
    no_model = True
    retry_safe = True
    grading_timeout = 60
    metrics = {
        PRIMARY: metric("Task completion", "Every scored assertion passed", failure_score=0),
        "partial_credit": metric("Partial credit", "Fraction of scored assertions passed", failure_score=0),
    }

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        options = fields(config, {"counts": None}, required=("automationbench_python", "members"))
        members = members_by_split(options["members"])
        counts = {split: len(names) for split, names in members.items()}
        if options["counts"] not in (None, counts):
            raise ValueError("AutomationBench counts differ from explicit members")
        python = text(options["automationbench_python"], "automationbench_python")
        return dict(
            automationbench_python=os.path.abspath(Path(base_dir or Path.cwd()) / python),
            members=members,
            counts=counts,
        )

    @classmethod
    def input_resources(cls, config):
        return [dict(field="automationbench_python", path=config["automationbench_python"], kind="file")]

    @classmethod
    def prepare(cls, config, context):
        selection = config["members"]
        names = [name for split in SPLITS for name in selection[split]]
        timeout = 120 if context.deadline is None else min(120, context.deadline - time.time())
        if timeout <= 0:
            raise TimeoutError("AutomationBench preparation deadline expired")
        python = config["automationbench_python"]
        rows = asyncio.run(run_sidecar(python, "prepare", dict(names=names), timeout=timeout, cwd=gettempdir()))
        if set(rows) != set(names):
            different = sorted(set(names).symmetric_difference(rows))
            raise ValueError(f"AutomationBench task IDs differ from upstream: {', '.join(different)}")
        tasks, public, private = [], [], {}
        for split in SPLITS:
            for name in selection[split]:
                row = rows[name]
                grading, execution = row["grading"], row["execution"]
                if grading["info"]["task_name"] != name or execution["name"] != name:
                    raise ValueError("AutomationBench task name changed")
                validate_prompt(execution["prompt"])
                if execution["prompt"] != grading["prompt"] or execution.keys() != {"name", "prompt", "world"}:
                    raise ValueError("Invalid AutomationBench public execution input")
                ref = context.write_json(f"public/automationbench/{name}.json", execution)
                public.append(ref)
                private[name] = context.write_json(f"private/automationbench/{name}.json", grading)
                tasks.append(
                    Task(
                        name,
                        ref["sha256"],
                        split,
                        dict(prompt=execution["prompt"][1]["content"]),
                        execution_input=dict(environment=dict(task=ref)),
                    )
                )
        return prepared_benchmark(
            tasks=tasks,
            public_artifacts=public,
            private_artifacts=list(private.values()),
            grader_id=GRADER,
            runtime_id=digest(encode(dict(grader=GRADER))),
            metrics=cls.metrics,
            primary_metric=PRIMARY,
            execution=execution_config(python),
            grading=dict(records=private),
        )

    @classmethod
    def create(cls, prepared, context):
        conditions = prepared["conditions"]
        records = conditions["grading"]["records"]
        if (
            conditions["grader_id"] != GRADER
            or conditions["metrics"] != cls.metrics
            or conditions["execution"] != execution_config(context.config["automationbench_python"])
        ):
            raise ValueError("AutomationBench grading conditions changed")
        expected = [(name, split) for split in SPLITS for name in context.config["members"][split]]
        actual = [(task["task_id"], task["split"]) for task in prepared["tasks"]]
        if actual != expected or set(records) != {name for name, _ in expected}:
            raise ValueError("AutomationBench prepared membership changed")
        for task in prepared["tasks"]:
            ref = task["execution_input"]["environment"]["task"]
            if (
                ref not in prepared["public_artifacts"]
                or task["content_id"] != ref["sha256"]
                or records[task["task_id"]] not in prepared["private_artifacts"]
            ):
                raise ValueError("AutomationBench task references changed")
        return cls(context, records)

    def __init__(self, context, records):
        self.context = context
        self.records = records

    def grade(self, task, result, *, timeout):
        try:
            expected = episode_identity(task, result["snapshot_id"])
            ref = self.records[task.task_id]
            if result["status"] != "completed" or any(
                result[key] != expected[key] for key in ("task_id", "content_id", "repetition")
            ):
                raise ValueError("AutomationBench execution identity mismatch")
            episode = load_json_strict(self.context.read_execution_artifact(result, ARTIFACT))
            if episode.keys() != {"identity", "world"} or episode["identity"] != expected:
                raise ValueError("AutomationBench state identity mismatch")
            row = load_json_strict(self.context.read_artifact(ref))
            scores = asyncio.run(
                run_sidecar(
                    self.context.config["automationbench_python"],
                    "grade",
                    dict(row=row, world=episode["world"]),
                    timeout=timeout,
                    cwd=gettempdir(),
                )
            )
            partial = scores["partial_credit"]
            if scores.keys() != self.metrics.keys() or type(partial) not in (int, float) or not 0 <= partial <= 1:
                raise ValueError("Invalid AutomationBench official scores")
            strict = scores[PRIMARY]
            if type(strict) not in (int, float) or strict != float(partial == 1):
                raise ValueError("AutomationBench strict score differs from its partial credit")
            return dict(scores=scores, artifacts=[])
        except ExecutionUncertain:
            raise
        except (KeyError, TypeError, ValueError, RuntimeError, OSError) as exc:
            raise AdapterError("AutomationBench official scoring failed", fatal=True) from exc
