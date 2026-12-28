# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Importable components for Recipe behavior and real-process recovery tests."""

import json
import time
from pathlib import Path
from types import SimpleNamespace

from corsi.contracts.benchmark import AdapterError
from corsi.substrate.configuration import fields
from tests.support.benchmark import prepare_benchmark


class Target:
    execution_timeout = 5
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(config, {})

    def __init__(self):
        self.runtime = None

    @classmethod
    def from_runtime(cls, config, runtime):
        if not ("private_artifacts" not in runtime):
            raise AssertionError
        if not ("grading" not in runtime["conditions"]):
            raise AssertionError
        instance = cls()
        instance.runtime = runtime
        return instance

    def execute(self, snapshot_id, task, *, timeout):
        return dict(status="completed", output=1, elapsed=0.01)


class GitWorkspaceTarget(Target):
    @classmethod
    def validate_execution_spec(cls, config, spec):
        del config
        if spec.get("workspace") != {"kind": "git"} or spec.get("result") != {"kind": "git_patch"}:
            raise ValueError("GitWorkspaceTarget requires git workspace and git_patch result")


class Benchmark:
    grading_timeout = 5
    retry_safe = True
    grader_id, runtime_id = "recipe-test-grader", "recipe-test-runtime"
    metrics = {"score": dict(unit="count", direction="maximize", aggregation="mean", zero_is_failure=True)}
    failure_scores = None

    @classmethod
    def resolve_config(cls, config, *, base_dir):
        result = fields(config, dict(log=None, failures=0, invalid=False, delay=0))
        if result["log"] is not None:
            result["log"] = str((base_dir / result["log"]).resolve())
        return result

    @classmethod
    def prepare(cls, config, context):
        count = 0
        if config["log"]:
            path = Path(config["log"])
            with path.open("a") as stream:
                stream.write(context.execution_id + "\n")
            count = len(path.read_text().splitlines())
        if config["delay"] and count == 1:
            time.sleep(config["delay"])
        if count <= config["failures"]:
            raise AdapterError("temporary preparation failure", retryable=True)
        public = context.write_json("public/input.json", {"value": 1})
        private = context.write_json("private/answer.json", {"answer": 1})
        return prepare_benchmark(
            cls,
            [
                dict(
                    task_id=split,
                    content_id="content-" + split,
                    split=split,
                    public_input={"data": private if config["invalid"] else public},
                )
                for split in ("train", "val", "test")
            ],
            public=[public],
            private=[private],
            grading={"answer": private},
        )

    @classmethod
    def create(cls, prepared, context):
        if not (prepared["private_artifacts"]):
            raise AssertionError
        return cls()

    def grade(self, task, output, *, timeout):
        return dict(scores={"score": output["payload"]}, artifacts=[])


class Usage:
    @staticmethod
    def model_dump(**kwargs):
        return dict(input_tokens=20, output_tokens=10)


class OfflineModel:
    metering = "external"

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(config, {"log": "model.jsonl"})
        result["log"] = str((base_dir / result["log"]).resolve())
        return result

    def __init__(self, log):
        self.log = Path(log)

    async def invoke(self, *, messages):
        with self.log.open("a") as stream:
            stream.write(json.dumps(messages) + "\n")
        response = {
            "operations": [
                {
                    "op": "replace",
                    "path": "solver.py",
                    "old_text": "return 1",
                    "new_text": "return 1  # optimized",
                }
            ]
        }
        return SimpleNamespace(content=json.dumps(response), usage_metadata=Usage(), response_model="offline")
