# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Recipe Benchmark for a fixed private SWE-bench instance manifest."""

import re
from pathlib import Path

from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.contracts.benchmark import (
    AdapterError,
    Task,
    metric,
    prepared_benchmark,
    validate_execution_input,
)
from corsi.substrate.configuration import fields, text
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.metering.external_usage import reported_token_counts
from corsi.substrate.storage._archive_storage import read_regular

from .local_images import available_instances, image_options
from .official import EVALUATOR_VERSION, evaluate_patch, evaluator_id
from .scoring import DependencySetupError, ScoringError

EXECUTION = {"workspace": {"kind": "git"}, "result": {"kind": "git_patch"}}


class SWEBench:
    """Prepare named tasks and grade structured Target patch outputs."""

    metering = "none"
    no_model = True
    retry_safe = False
    grading_timeout = 1800
    grader_id = f"swebench:{EVALUATOR_VERSION}"
    metrics = {
        "resolved": dict(
            metric("Resolved", "Fraction of SWE-bench instances resolved under official grading", failure_score=0),
            zero_is_failure=True,
        ),
        "tokens": metric(
            "Tokens",
            "Complete Target input and output tokens",
            failure_score=0,
            unit="token",
            direction="minimize",
            format="integer",
        ),
    }

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        options = fields(config, {"local_images": None}, required=("manifest",))
        path = Path(text(options["manifest"], "manifest"))
        return {"manifest": str((Path(base_dir) / path).resolve()), **image_options(config)}

    @classmethod
    def input_resources(cls, config):
        return [dict(field="manifest", path=config["manifest"], kind="file")]

    @classmethod
    def prepare(cls, config, context):
        manifest = Path(config["manifest"])
        rows = load_json_strict(read_regular(manifest.parent, manifest.name))
        if not isinstance(rows, list) or not rows:
            raise ValueError("Expected a nonempty SWE-bench instance manifest")
        tasks, private = [], {}
        for item in rows:
            if not isinstance(item, dict) or item.keys() != {"split", "instance", "workspace_artifact"}:
                raise ValueError("Expected split, instance and workspace artifact in every SWE-bench manifest entry")
            row, split = item["instance"], item["split"]
            if not isinstance(row, dict) or split not in ("train", "val", "test"):
                raise ValueError("Invalid SWE-bench instance or split")
            instance_id = text(row.get("instance_id"), "instance_id")
            if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", instance_id):
                raise ValueError("Invalid SWE-bench instance ID")
            if instance_id in private:
                raise ValueError("SWE-bench instances must be unique across splits")
            commit = text(row.get("base_commit"), "base_commit")
            if not re.fullmatch(r"[0-9a-f]{40}", commit):
                raise ValueError("SWE-bench base_commit must be a full Git commit ID")
            prompt = text(row.get("problem_statement"), "problem_statement")
            repository = text(row.get("repo"), "repo")
            workspace = dict(base_commit=commit, artifact=item["workspace_artifact"])
            binding = {"workspace": workspace}
            validate_execution_input(EXECUTION, binding)
            identity = dict(prompt=prompt, repo=repository, workspace=workspace)
            task = Task(
                instance_id,
                digest(encode(identity)),
                split,
                {"prompt": prompt},
                execution_input=binding,
            )
            tasks.append(task.to_record())
            private[instance_id] = dict(instance=row, content_id=task.content_id, split=split)
        images = image_options(config)
        if images:
            pinned = available_instances(private, images["local_images"])
            if pinned.keys() != private.keys():
                raise ValueError("Missing required SWE-bench local image")
            for instance_id, image_id in pinned.items():
                private[instance_id]["image_id"] = image_id
        reference = context.write_json("private/swebench-instances.json", private)
        grader = evaluator_id(**images)
        return prepared_benchmark(
            tasks=tasks,
            private_artifacts=[reference],
            public_artifacts=[],
            grader_id=grader,
            runtime_id=digest(encode([grader, reference["sha256"], tasks])),
            metrics=cls.metrics,
            primary_metric="resolved",
            execution=EXECUTION,
            grading=dict(instances=reference, **images),
        )

    @classmethod
    def create(cls, prepared, context):
        conditions = prepared["conditions"]
        reference = conditions["grading"]["instances"]
        images = image_options(conditions["grading"])
        if (
            conditions["grader_id"] != evaluator_id(**images)
            or conditions["metrics"] != cls.metrics
            or reference not in prepared["private_artifacts"]
        ):
            raise ValueError("SWE-bench grading conditions changed")
        return cls(context, reference, **images)

    def __init__(self, context, reference, *, local_images=None):
        self.images = {} if local_images is None else dict(local_images=local_images)
        self.context = context
        self.reference = reference

    def grade(self, task, output, *, timeout):
        try:
            private = load_json_strict(self.context.read_artifact(self.reference))
        except (OSError, ValueError) as exc:
            raise AdapterError("Private SWE-bench grading artifact changed", fatal=True) from exc
        reference = private.get(task.task_id)
        if reference is None or reference["content_id"] != task.content_id or reference["split"] != task.split:
            raise AdapterError("SWE-bench grading task identity mismatch", fatal=True)
        evidence = output.get("payload")
        invalid_patch = "Missing or mismatched SWE-bench patch output"
        if output.get("status") != "completed" or not isinstance(evidence, dict):
            raise AdapterError(invalid_patch, fatal=True)
        identity = (evidence.get("task_id"), evidence.get("content_id"), evidence.get("repetition"))
        expected_identity = (task.task_id, task.content_id, task.repetition)
        if identity != expected_identity:
            raise AdapterError(invalid_patch, fatal=True)
        if tuple(output.get(key) for key in ("task_id", "content_id", "repetition")) != expected_identity:
            raise AdapterError(invalid_patch, fatal=True)
        try:
            patch = self.context.read_execution_artifact(output, "git_patch").decode("utf-8")
        except (OSError, ValueError, KeyError) as exc:
            raise AdapterError(invalid_patch, fatal=True) from exc

        invalid_billing = "SWE-bench Target billing incomplete"
        usage = evidence.get("usage")
        if not isinstance(usage, dict):
            raise AdapterError(invalid_billing, fatal=True)
        if "usage_source" in evidence:
            if (
                evidence["usage_source"] not in ("acp", "session")
                or evidence.get("external_usage_complete") is not False
                or evidence.get("usage_unknown") is not False
            ):
                raise AdapterError(invalid_billing, fatal=True)
            if reported_token_counts(evidence.get("reported_usage")) != usage:
                raise AdapterError(invalid_billing, fatal=True)
        elif evidence.get("external_usage_complete") is not True:
            from corsi.substrate.sandbox.audit import verified_rate_limit_recovery

            recovered = evidence.get("recovered_gateway_rate_limit") is True
            if not recovered or not verified_rate_limit_recovery(evidence.get("trace"), usage):
                raise AdapterError(invalid_billing, fatal=True)
        total, prompt, completion = (usage.get(key) for key in ("total_tokens", "prompt_tokens", "completion_tokens"))
        if any(type(value) is not int or value < 0 for value in (total, prompt, completion)):
            raise AdapterError(invalid_billing, fatal=True)
        if total != prompt + completion:
            raise AdapterError(invalid_billing, fatal=True)
        try:
            options = dict(self.images, image_id=reference["image_id"]) if self.images else {}
            result = evaluate_patch(reference["instance"], patch, timeout=timeout, **options)
        except DependencySetupError as exc:
            # No test container ran. The evaluator can retry only grading using
            # the same completed Target output after the dependency network settles.
            raise AdapterError(str(exc), retryable=True, wait=30) from exc
        except ScoringError as exc:
            raise AdapterError(str(exc), fatal=True) from exc
        if "usage_source" in evidence:
            result = dict(result, usage_source=evidence["usage_source"])
        artifact = self.context.write_artifact(f"swebench-grades/{result['run_id']}.json", encode(result))
        return dict(
            scores={"resolved": result["resolved"], "tokens": usage["total_tokens"]},
            artifacts=[artifact],
        )
