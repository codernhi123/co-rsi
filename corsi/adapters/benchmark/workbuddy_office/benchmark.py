# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tencent WorkBuddy Office v1.0: public task images and private snapshot grading."""

import asyncio
import os
import re
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from corsi.adapters.benchmark.judge.client import empty_usage, token_usage
from corsi.adapters.benchmark.judge.identity import implementation_identity
from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.contracts.benchmark import (
    AdapterError,
    Task,
    metric,
    observed_tokens,
    prepared_benchmark,
    validate_execution_input,
)
from corsi.contracts.evaluation import ExecutionUncertain
from corsi.contracts.evaluation_artifacts import ArtifactManifest
from corsi.substrate.configuration import fields, integer, text
from corsi.substrate.sandbox.payload import pack_relative_tar, safe_extract_tar
from corsi.substrate.storage._archive_storage import read_regular

from . import composite, dataset, rule, verifier, worker, workspace

_SPEC = dict(workspace=dict(kind="sandbox_image"), result=dict(kind="sandbox_artifacts"))


def _private(task):
    root = task.parents[1]
    paths = [root / "dataset.toml", task / "instruction.md", task / "task.toml"]
    for folder in (root / "shared/verifier", task / "tests"):
        paths.extend(p for p in folder.rglob("*") if p.is_file())
    names = sorted(p.relative_to(root).as_posix() for p in paths)
    return pack_relative_tar({name: read_regular(root, name) for name in names})


def _deadline(timeout):
    outer = os.environ.get("CORSI_EXECUTION_DEADLINE")
    if outer:
        timeout = min(timeout, float(outer) - time.time())
    return time.monotonic() + timeout - min(15, max(0, timeout * 0.25))


class RuleOffice:
    scoring = "rules"
    metering = "none"
    no_model = True
    retry_safe = False
    grading_timeout = 1800
    grader_id = "workbuddy-office:v1.0:rule:v2"

    @classmethod
    def implementation_dependencies(cls, config):
        return (workspace.grade_snapshot, verifier.verify, rule.receipt, worker.judge, composite.judge)

    @classmethod
    def _implementation(cls):
        return implementation_identity(
            __file__,
            workspace.__file__,
            verifier.__file__,
            rule.__file__,
            worker.__file__,
            composite.__file__,
            dataset.__file__,
        )

    @staticmethod
    def _metrics(scoring):
        metrics = dict(
            score=metric("Office score", "Alias of the selected Office reward", failure_score=0, visibility="detail"),
            rules_score=metric("Office rules", "Official rule test pass rate", failure_score=0),
            tokens=observed_tokens(),
        )
        if scoring == "composite":
            metrics["judge_score"] = metric("Office judge", "Official rubric score", failure_score=0)
            metrics["composite_score"] = metric("Office composite", "Official merged reward", failure_score=0)
            return metrics, "composite_score"
        return metrics, "rules_score"

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        options = fields(
            config,
            dict(timeout=1800, sandbox_backend="docker", sandbox_options={}),
            required=("manifest", "image") if cls.no_model else ("manifest", "image", "judge_model"),
        )
        dataset.DATASET.resolve_input_paths(options, base_dir)
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9./:@_-]*", text(options["image"], "image")):
            raise ValueError("Invalid Office base image")
        text(options["sandbox_backend"], "sandbox_backend")
        if not isinstance(options["sandbox_options"], dict):
            raise ValueError("Expected Office sandbox_options mapping")
        integer(options["timeout"], "timeout", 1)
        if not cls.no_model:
            options["judge_model"] = composite.options(options["judge_model"])
        return options

    @staticmethod
    def input_resources(config):
        return [dict(field="manifest", path=config["manifest"], kind="file")]

    @classmethod
    def prepare(cls, config, context, *, image_resolver=None):
        settings = cls.resolve_config(config, base_dir=Path.cwd())
        manifest = settings.pop("manifest")
        settings["scoring"] = cls.scoring
        settings["judge_model"] = None if cls.no_model else worker.runtime(settings["judge_model"])
        packages = {}
        tasks = []
        for split, key, task in dataset.verified_tasks(manifest):
            prompt = read_regular(task, "instruction.md").decode("utf-8")
            image = workspace.task_image(task, settings["image"], image_resolver)
            execution = dict(
                workspace=dict(
                    image=image,
                    working_dir="/workspace",
                    resources=dict(cpu_cores=2, memory_mb=4096, isolation_level="runc"),
                )
            )
            validate_execution_input(_SPEC, execution)
            ref = context.write_bytes(f"private/office/{key}.tar", _private(task))
            packages[key] = ref
            tasks.append(Task(key, ref["sha256"], split, dict(prompt=prompt), execution_input=execution))
        grading = dict(settings=settings, packages=packages, implementation=cls._implementation())
        runtime = digest(encode([cls.grader_id, grading, [t.to_record() for t in tasks]]))
        metrics, primary = cls._metrics(cls.scoring)
        return prepared_benchmark(
            tasks=tasks,
            public_artifacts=[],
            private_artifacts=list(packages.values()),
            grader_id=cls.grader_id,
            runtime_id=runtime,
            metrics=metrics,
            primary_metric=primary,
            execution=_SPEC,
            grading=grading,
        )

    @classmethod
    def create(cls, prepared, context):
        conditions = prepared["conditions"]
        grading = conditions["grading"]
        runtime = digest(encode([cls.grader_id, grading, prepared["tasks"]]))
        metrics, primary = cls._metrics(cls.scoring)
        expected = dict(
            grader_id=cls.grader_id, runtime_id=runtime, metrics=metrics, execution=_SPEC, primary_metric=primary
        )
        changed = any(conditions.get(key) != value for key, value in expected.items())
        meter = dict(mode=cls.metering, no_model=cls.no_model)
        if conditions.get("grading_metering", meter) != meter or grading.get("implementation") != cls._implementation():
            raise ValueError("Office metering or implementation changed")
        settings = grading["settings"]
        route = settings["judge_model"]
        if settings["scoring"] != cls.scoring or route != (None if cls.no_model else worker.runtime(route["config"])):
            raise ValueError("Office runtime changed")
        if changed or any(ref not in prepared["private_artifacts"] for ref in grading["packages"].values()):
            raise ValueError("Office grading conditions changed")
        return cls(context, grading, runtime)

    def __init__(self, context, grading, runtime):
        self.context = context
        self.settings = grading["settings"]
        self.packages = grading["packages"]
        self.runtime = runtime
        self.metrics, self.primary_metric = self._metrics(self.settings["scoring"])

    def _manifest(self, task, result):
        if result.get("status") != "completed" or not result.get("snapshot_id"):
            raise ValueError("Expected completed Office execution")
        raw = self.context.read_execution_artifact(result, "sandbox_manifest")
        manifest = ArtifactManifest.from_json(raw.decode())
        if manifest.handoff_mode != "snapshot" or not manifest.snapshot_ref:
            raise ValueError("Office requires a snapshot; bundles cannot prove completeness")
        identity = (manifest.snapshot_id, manifest.task_id, manifest.run_id)
        if not manifest.execution_id or identity != (result["snapshot_id"], task.task_id, self.context.run_id):
            raise ValueError("Office manifest identity mismatch")
        for field in ("task_id", "content_id", "repetition"):
            if result.get(field, getattr(task, field)) != getattr(task, field):
                raise ValueError("Office execution identity mismatch")
        return manifest

    def grade(self, task, result, *, timeout):
        deadline = _deadline(min(timeout, self.settings["timeout"]))
        audit = dict(
            task_id=task.task_id, content_id=task.content_id, repetition=task.repetition, runtime_id=self.runtime
        )
        try:
            ref = self.packages[task.task_id]
            if task.content_id != ref["sha256"]:
                raise ValueError("Office task identity mismatch")
            manifest = self._manifest(task, result)
            audit["manifest"] = manifest.to_dict()
            verified = asyncio.run(self._verify(manifest, task, ref, deadline, audit))
        except workspace.InvalidWorkspace:
            verified = dict(
                score=0.0,
                rules_score=0.0,
                judge_score=None if self.no_model else 0.0,
                evidence=dict(rejection="invalid_workspace"),
            )
        except ExecutionUncertain:
            raise
        except Exception as exc:
            audit["error"] = type(exc).__name__
            evidence = exc.evidence if isinstance(exc, verifier.VerificationError) else {}
            facts = self._facts(audit, evidence)
            raise AdapterError("Office verification unavailable", fatal=True, facts=facts) from exc
        audit.update(score=verified["score"], rules_score=verified["rules_score"], judge_score=verified["judge_score"])
        scores = dict(score=verified["score"], rules_score=verified["rules_score"])
        if not self.no_model:
            scores.update(composite_score=verified["score"], judge_score=verified["judge_score"])
        graded = dict(scores=scores, **self._facts(audit, verified["evidence"]))
        if task.split == "train":
            graded["public_feedback"] = dict(scoring=self.settings["scoring"], scores=scores.copy())
        return graded

    async def _verify(self, manifest, task, ref, deadline, audit):
        backend = workspace.acquire(self.settings)
        async with workspace.owned_snapshot(backend, manifest):
            if manifest.missing_optional or manifest.schema_version != "1.0":
                raise ValueError("Incomplete or unsupported Office manifest")
            if manifest.working_dir != "/workspace":
                raise ValueError("Office requires /workspace")
            if manifest.rejected_unsafe:
                raise workspace.InvalidWorkspace("Unsafe candidate workspace")
            package = self.context.read_artifact(ref)
            if digest(package) != task.content_id:
                raise ValueError("Office private package changed")
            with TemporaryDirectory(prefix="office-grade-") as tmp:
                root = Path(tmp) / dataset.SOURCE
                safe_extract_tar(package, root)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Office deadline exceeded")
                return await workspace.grade_snapshot(
                    backend,
                    manifest,
                    self.settings,
                    root / "tasks" / task.task_id,
                    remaining,
                    audit,
                )

    def _facts(self, audit, evidence):
        audit["evidence"] = evidence
        facts = {}
        if not self.no_model:
            facts["token_usage"] = token_usage(
                evidence.get("usage", empty_usage()), provider=self.usage_provider, model=self.usage_model
            )
        try:
            facts["artifacts"] = [self.context.write_artifact("office-grade.json", encode(audit))]
        except Exception as exc:
            raise AdapterError("Cannot save Office evidence", fatal=True, facts=facts) from exc
        return facts


class CompositeOffice(RuleOffice):
    scoring = "composite"
    no_model = False
    metering = "external"
    usage_provider = "openai_compatible"
    grader_id = "workbuddy-office:v1.0:composite:v2"

    @property
    def usage_model(self):
        return self.settings["judge_model"]["config"]["model"]
