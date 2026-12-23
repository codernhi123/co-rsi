# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Validate ACE Train input derivation before delegating to the unchanged grader."""

import hashlib
import json
from copy import deepcopy
from dataclasses import replace

from corsi.adapters.benchmark.binding import create_instance, resolve_reference, resolve_type
from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.contracts.benchmark import AdapterError
from corsi.substrate.configuration import fields
from corsi.substrate.json_io import load_json_strict

PREFIX = "REFLECTION FROM THE PREVIOUS ATTEMPT:\n"


def implementation(binding):
    cls = resolve_type(binding)
    if not getattr(cls, "accepts_text_answer", False) or not getattr(cls, "no_model", False):
        raise ValueError("ACE reflection grading requires a supported answer benchmark")
    return cls


class ACEReflectionBenchmark:
    retry_safe = True
    grading_timeout = 10
    no_model = True
    metering = "none"

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        value = fields(config, {}, ("benchmark",))
        binding = resolve_reference(value["benchmark"])
        if binding.get("metering", "none") != "none":
            raise ValueError("ACE reflection requires a no-model answer scorer")
        inner = implementation(binding)
        binding["config"] = inner.resolve_config(binding["config"], base_dir=base_dir)
        return dict(benchmark=binding)

    @classmethod
    def input_resources(cls, config):
        binding = config["benchmark"]
        declare = getattr(implementation(binding), "input_resources", None)
        if declare is None:
            return []
        return [dict(item, field=f"benchmark.config.{item['field']}") for item in declare(binding["config"])]

    @classmethod
    def implementation_dependencies(cls, config):
        binding = config["benchmark"]
        inner = implementation(binding)
        dependencies = getattr(inner, "implementation_dependencies", None)
        return (inner, *(dependencies(binding["config"]) if dependencies else ()))

    @classmethod
    def prepare(cls, config, context):
        binding = config["benchmark"]
        prepared = implementation(binding).prepare(binding["config"], context)
        origins = context.write_json("private/ace-original-tasks.json", {t["task_id"]: t for t in prepared["tasks"]})
        prepared["private_artifacts"].append(origins)
        prepared["conditions"]["grading"]["ace_original_tasks"] = origins
        identity = dict(
            original=prepared["conditions"]["runtime_id"],
            ace_origins_sha256=origins["sha256"],
        )
        prepared["conditions"]["runtime_id"] = digest(encode(identity))
        return prepared

    @classmethod
    def create(cls, prepared, context):
        origins = prepared["conditions"]["grading"]["ace_original_tasks"]
        if origins not in prepared["private_artifacts"]:
            raise ValueError("ACE original tasks must be a private grading artifact")
        binding = context.config["benchmark"]
        inner = create_instance(
            implementation(binding),
            prepared,
            _InnerContext(context, binding["config"]),
        )
        return cls(inner, context, origins)

    def __init__(self, inner, context, origins):
        self.inner, self.context, self.origins = inner, context, origins

    def grade(self, task, result, *, timeout):
        try:
            origins = load_json_strict(self.context.read_artifact(self.origins))
        except (OSError, ValueError) as exc:
            raise AdapterError(f"Private grading artifact changed or is invalid: {exc}", fatal=True) from exc
        original = origins.get(task.task_id)
        if original is None or original["split"] != task.split:
            raise AdapterError("ACE original task identity mismatch", fatal=True)
        if (result["task_id"], result["content_id"], result["repetition"]) != (
            task.task_id,
            task.content_id,
            task.repetition,
        ):
            raise AdapterError("ACE reflected output identity mismatch", fatal=True)
        public = original["public_input"]
        if task.public_input == public:
            if task.content_id != original["content_id"]:
                raise AdapterError("ACE original task identity changed", fatal=True)
            return self.inner.grade(task, result, timeout=timeout)
        key = "prompt" if isinstance(public.get("prompt"), str) else "question"
        text = task.public_input.get(key)
        suffix = "\n" + public.get(key, "")
        other = {k: v for k, v in task.public_input.items() if k != key}
        expected_other = {k: v for k, v in public.items() if k != key}
        invalid = "Invalid ACE Train reflection derivation"
        if task.split != "train" or not isinstance(text, str) or not isinstance(public.get(key), str):
            raise AdapterError(invalid, fatal=True)
        if not text.startswith(PREFIX) or not text.endswith(suffix):
            raise AdapterError(invalid, fatal=True)
        if other != expected_other or len(text) < len(PREFIX) + len(suffix):
            raise AdapterError(invalid, fatal=True)
        # Current ACE retains the frozen dataset content identity for its Train
        # override. Also recognize the pinned predecessor's derived-input hash.
        derived_id = hashlib.sha256(json.dumps(task.public_input, sort_keys=True).encode()).hexdigest()
        if task.content_id not in (original["content_id"], derived_id):
            raise AdapterError("ACE reflected task hash mismatch", fatal=True)
        # Only the local grading view is canonicalized. Archive/execution retain
        # the actual derived input and identity; private answers are unchanged.
        canonical = replace(task, content_id=original["content_id"], public_input=deepcopy(public))
        return self.inner.grade(canonical, dict(result, content_id=canonical.content_id), timeout=timeout)


class _InnerContext:
    def __init__(self, context, config):
        self.config = config
        self.directory, self.run_id, self.root_id = (
            context.directory,
            context.run_id,
            context.root_id,
        )
        self.dispatch = context.dispatch
        self.read_artifact = context.read_artifact
        self.write_artifact = context.write_artifact
