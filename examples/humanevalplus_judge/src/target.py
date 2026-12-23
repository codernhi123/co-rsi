"""Read frozen source artifacts for judge calibration, without generating code."""

import re

from corsi.substrate.configuration import fields
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore


class CodeFilesTarget:
    no_model = True
    metering = "none"
    retry_safe = True
    execution_timeout = 10

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(config, {})

    @classmethod
    def from_runtime(cls, config, runtime):
        return cls(runtime["directory"])

    def __init__(self, directory):
        self.directory = directory

    def execute(self, snapshot_id, task, *, timeout):
        if not re.fullmatch(r"HumanEval/\d+", task.task_id):
            raise ValueError("Unexpected HumanEval task ID")
        files = (
            SnapshotStore(self.directory, FileRules(lambda _: True, "humaneval-calibration"), create=False)
            .load(snapshot_id)
            .files
        )
        source = files[task.task_id.replace("/", "_") + ".py"].content.decode()
        return dict(status="completed", output=None, answer=source, elapsed=0.0)
