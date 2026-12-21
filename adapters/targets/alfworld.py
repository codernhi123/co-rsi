# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bind a selected snapshot to one verified game and its archived action transcript."""

from adapters.benchmarks.alfworld.benchmark import identity, receipt
from corsi.adapters.benchmarks.pinned_data import digest
from corsi.adapters.targets.local import LocalTarget
from corsi.contracts.benchmark import AdapterError
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.storage._archive_storage import read_regular


class ALFWorldTarget(LocalTarget):
    @classmethod
    def input_resources(cls, config):
        # The Benchmark owns both the frozen game and the simulator interpreter.
        return []

    def _task_context(self, task, snapshot_id):
        context = super()._task_context(task, snapshot_id)
        try:
            world = self.execution["alfworld"]
            ref = world["games"][task.task_id]
            payload = read_regular(self.directory, ref["path"])
            if (
                digest(payload) != ref["sha256"]
                or task.content_id != ref["sha256"]
                or task.split != task.task_id.split(":")[0]
            ):
                raise ValueError("ALFWorld task identity mismatch")
            context["alfworld"] = dict(
                python=world["python"], game=load_json_strict(payload), identity=identity(task, snapshot_id)
            )
        except (KeyError, TypeError, OSError, ValueError) as exc:
            raise AdapterError("Missing or changed ALFWorld execution data", fatal=True) from exc
        return context

    def execute_with_recovery(self, snapshot_id, task, *, timeout, previous_failures):
        result = super().execute_with_recovery(snapshot_id, task, timeout=timeout, previous_failures=previous_failures)
        try:
            receipt(result["answer"], identity(task, snapshot_id))
            (evidence,) = result["artifacts"]
        except (KeyError, TypeError, ValueError) as exc:
            raise AdapterError("Invalid ALFWorld execution receipt", fatal=True, facts=result) from exc
        result["result_artifacts"] = dict(alfworld_episode=evidence)
        return result
