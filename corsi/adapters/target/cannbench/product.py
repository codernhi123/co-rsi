# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Evaluate the source snapshot itself, without generating a new implementation."""

import uuid

from corsi.adapters.shared.project_bundle import digest, pack
from corsi.adapters.target.base import SnapshotTarget
from corsi.substrate.configuration import fields, text


class CannBenchProduct(SnapshotTarget):
    metering = "none"
    # Physical measurement moved here; only receipt acceptance is retry-safe.
    retry_safe = False
    execution_timeout = 60

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(config, {}, ("operator",))
        text(result["operator"], "operator")
        return result

    @classmethod
    def from_runtime(cls, config, runtime):
        if runtime["conditions"].get("fixed_operator") != config["operator"]:
            raise ValueError("Target operator differs from benchmark")
        from corsi.adapters.target.cannbench.execution import CannBenchExecution

        value = cls(runtime["directory"], config["operator"])
        value.execution = CannBenchExecution.from_runtime(runtime)
        value.execution_timeout = value.execution.config["eval"]["timeout"]
        return value

    def __init__(self, directory, operator):
        super().__init__(directory)
        self.operator = operator
        self.execution = None

    @staticmethod
    def include_resource(path):
        return path.startswith("project/")

    def run_candidate(self, candidate, snapshot_id, task, *, timeout):
        if task.public_input["spec_dir"] != self.operator:
            raise ValueError("Unexpected operator task")
        project = candidate / "project"
        if not (project / "build.sh").is_file():
            raise ValueError("Product snapshot has no project/build.sh")
        data = pack(project)
        relative = f"target-outputs/{uuid.uuid4().hex}.tar.gz"
        path = self.directory / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        reference = dict(path=relative, sha256=digest(data))
        if self.execution is None:
            raise ValueError("CANN Target requires a prepared measurement binding")
        receipt = self.execution.score_project(snapshot_id, task, data, reference, timeout=timeout)
        return dict(
            status="completed",
            output=dict(
                snapshot_id=snapshot_id,
                task_id=task.task_id,
                content_id=task.content_id,
                repetition=task.repetition,
                project=reference,
            ),
            score_receipt=receipt,
            artifacts=receipt["artifacts"],
        )
