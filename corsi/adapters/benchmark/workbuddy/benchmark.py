# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Single-deliverable benchmark adapter for WorkBuddy Office v1.0 spreadsheets."""

import re
import tarfile
from functools import partial
from pathlib import Path
from xml.etree import ElementTree

from corsi.adapters.benchmark.judge.checks import digest, encode
from corsi.adapters.benchmark.judge.client import empty_usage, token_usage
from corsi.adapters.benchmark.judge.identity import implementation_identity
from corsi.contracts.benchmark import AdapterError, Task, metric, prepared_benchmark
from corsi.contracts.evaluation import ExecutionUncertain
from corsi.substrate.configuration import fields

from . import composite, dataset, handoff, rule, worker
from .rule import SAMPLE, run_rule


class WorkBuddyOffice:
    uses_rubric = False
    metering = "none"
    no_model = True
    retry_safe = False
    grading_timeout = 100
    grader_id = "workbuddy-office-v1.0:rule:single-output:v1"
    metrics = {
        "reward": metric("Rule", "Official deterministic test pass rate", failure_score=0),
        "success": metric("Full pass", "All required tests passed", failure_score=0),
    }

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        required = ("archive", "image", "tasks") + (("judge",) if cls.uses_rubric else ())
        opts = fields(config, {"splits": None, "include_inputs": False}, required=required)
        if cls.uses_rubric:
            opts["judge"] = composite.options(opts["judge"])
        if not isinstance(opts["image"], str) or not isinstance(opts["archive"], str) or not opts["archive"].strip():
            raise ValueError("Expected an Office archive path and Docker image ID")
        if not isinstance(opts["include_inputs"], bool) or not re.fullmatch(r"sha256:[0-9a-f]{64}", opts["image"]):
            raise ValueError("Expected boolean include_inputs and pinned Docker image ID")
        opts.update(archive=str((Path(base_dir or ".") / opts.get("archive")).resolve()))
        tasks = opts.get("tasks")
        if not isinstance(tasks, list) or not tasks or not all(isinstance(item, str) for item in tasks):
            raise ValueError("Expected a nonempty Office sample")
        if len(set(tasks)) != len(tasks) or not set(tasks) <= SAMPLE.keys():
            raise ValueError("Duplicate or unsupported Office task")
        splits = opts.get("splits")
        if splits is None:
            opts.update(splits=dict.fromkeys(tasks, "train"))
        elif not isinstance(splits, dict) or set(splits) != set(tasks):
            raise ValueError("Office splits must cover exactly the selected tasks")
        elif any(value not in ("train", "val", "test") for value in splits.values()):
            raise ValueError("Unknown Office split")
        return opts

    @classmethod
    def input_resources(cls, config):
        return [dict(field="archive", path=config.get("archive"), kind="file")]

    @classmethod
    def implementation_dependencies(cls, config):
        return (run_rule, worker.judge) if cls.uses_rubric else (run_rule,)

    @classmethod
    def _implementation(cls):
        files = [__file__, rule.__file__, handoff.__file__, dataset.__file__]
        if cls.uses_rubric:
            files.extend((composite.__file__, worker.__file__))
        return implementation_identity(*files)

    @classmethod
    def prepare(cls, config, context):
        tasks, public, private = handoff.prepare_tasks(config, context)
        identities = [{k: t[k] for k in ("task_id", "content_id", "split")} for t in tasks]
        grading = dict(packages=private, image=config["image"], tasks=identities, implementation=cls._implementation(),
                       manifest=digest([tasks, public]), archive_sha=rule.ARCHIVE_SHA)
        if cls.uses_rubric:
            grading["judge"] = worker.runtime(config["judge"])
        return cls._prepared(tasks, public, grading)

    @classmethod
    def _prepared(cls, tasks, public, grading):
        private = [grading["packages"][t["task_id"]] for t in tasks]
        return prepared_benchmark(
            tasks=tasks, public_artifacts=public, private_artifacts=private, grader_id=cls.grader_id,
            runtime_id=digest(grading), metrics=cls.metrics, primary_metric="reward",
            execution=handoff.EXECUTION, grading=grading,
        )

    @classmethod
    def create(cls, prepared, context):
        grading = prepared["conditions"]["grading"]
        tasks, public = prepared["tasks"], prepared["public_artifacts"]
        if grading.get("implementation") != cls._implementation() or grading.get("archive_sha") != rule.ARCHIVE_SHA:
            raise ValueError("Office implementation changed")
        expected = cls._prepared(tasks, public, grading)
        # PreparationCall adds metering after prepare(). Direct replay omits it.
        if "grading_metering" in prepared["conditions"]:
            expected["conditions"]["grading_metering"] = dict(mode=cls.metering, no_model=cls.no_model)
        if digest([tasks, public]) != grading.get("manifest") or prepared != expected:
            raise ValueError("Office preparation changed")
        if cls.uses_rubric and worker.runtime(grading["judge"]["config"]) != grading["judge"]:
            raise ValueError("Office judge runtime changed")
        return cls(grading, context)

    def __init__(self, grading, context):
        self.context = context
        self.grading = grading

    def grade(self, task, result, *, timeout):
        usage = empty_usage()
        try:
            return self._grade(task, result, timeout, usage)
        except AdapterError as exc:
            exc.facts.update(self._meter(usage))
            raise
        except ExecutionUncertain:
            raise
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError, ImportError, IndexError,
                tarfile.TarError, ElementTree.ParseError) as exc:
            raise AdapterError("Office grading unavailable", fatal=True, facts=self._meter(usage)) from exc

    def _grade(self, task, result, timeout, usage):
        match = next((t for t in self.grading.get("tasks") if t.get("task_id") == task.task_id), None)
        if not match or (task.content_id, task.split) != (match.get("content_id"), match.get("split")):
            raise AdapterError("Wrong Office task identity", fatal=True)
        expected = (task.task_id, task.content_id, task.repetition)
        if tuple(result.get(k) for k in ("task_id", "content_id", "repetition")) != expected:
            raise AdapterError("Wrong Office execution identity", fatal=True)
        if result.get("status") != "completed":
            raise AdapterError("No completed Office execution", fatal=True)
        output = handoff.submission(self.context, task, result)
        ref = self.grading["packages"][task.task_id]
        data = self.context.read_artifact(ref)
        judge = None
        if self.uses_rubric and output is not None:
            judge = partial(
                worker.judge, task=task.task_id, output=output, settings=self.grading["judge"], usage=usage,
            )
        report = run_rule(data, task.task_id, output, image=self.grading["image"], timeout=timeout,
                          judge=judge, package_sha=ref["sha256"])
        return self._result(task, output, report, usage)

    def _meter(self, usage):
        if not self.uses_rubric:
            return {}
        model = self.grading["judge"]["config"]["model"]
        return dict(token_usage=token_usage(usage, provider="openai_compatible", model=model))

    def _result(self, task, output, report, usage):
        report.update(task_id=task.task_id, submitted=output is not None)
        full = report["passed"] == report["total"] and output is not None
        if self.uses_rubric:
            if output is None:
                report.update(rubric=0, overall=0, rubric_total=0, rubric_passed=0)
            full = full and report["rubric_passed"] == report["rubric_total"]
            scores = dict(reward=report["overall"], rule=report["reward"], rubric=report["rubric"])
        else:
            scores = dict(reward=report["reward"])
        scores["success"] = float(full)
        ref = self.context.write_artifact("office/report.json", encode(report).encode())
        return dict(scores=scores, artifacts=[ref], **self._meter(usage))


class CompositeOffice(WorkBuddyOffice):
    """Official external grading with the same tasks and one isolated Rule invocation."""

    uses_rubric = True
    metering = "external"
    no_model = False
    retry_safe = False
    grading_timeout = 2000
    grader_id = "workbuddy-office-v1.0:composite:v1"
    metrics = {
        "reward": metric("Overall", "Official weighted score", failure_score=0),
        "rule": WorkBuddyOffice.metrics["reward"],
        "rubric": metric("Rubric", "Fraction of rubric items passed", failure_score=0),
        "success": metric("Full pass", "All Rule and rubric checks passed", failure_score=0),
    }
