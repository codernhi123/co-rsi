# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pass the paper snapshot identity to the benchmark.

The benchmark reads the snapshot directly.
"""

import time

from corsi.substrate.configuration import fields, text
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore


def load_files(directory, snapshot_id) -> dict:
    """path -> bytes of a stored snapshot (read-only)."""
    store = SnapshotStore(directory, FileRules(lambda _: True, "paper-artifact"), create=False)
    return {p: s.content for p, s in store.load(snapshot_id).files.items()}


class PaperSnapshotTarget:
    execution_timeout = 30
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(config, {"main": "main.tex"})
        text(result["main"], "main")
        return result

    @classmethod
    def from_runtime(cls, config, runtime):
        return cls(runtime["directory"], **config)

    def __init__(self, directory, main="main.tex"):
        self.directory, self.main = directory, main

    def execute(self, snapshot_id, task, *, timeout):
        started = time.perf_counter()
        try:
            files = load_files(self.directory, snapshot_id)
        except Exception as exc:  # noqa: BLE001 - reported as a failed execution
            return dict(
                status="failed",
                output=None,
                elapsed=time.perf_counter() - started,
                reason=f"{type(exc).__name__}: {exc}",
            )
        if self.main not in files:
            return dict(
                status="failed",
                output=None,
                elapsed=time.perf_counter() - started,
                reason=f"snapshot lacks {self.main}",
            )
        evidence = dict(
            snapshot_id=snapshot_id,
            task_id=task.task_id,
            content_id=task.content_id,
            repetition=task.repetition,
        )
        return dict(status="completed", output=evidence, elapsed=time.perf_counter() - started)
