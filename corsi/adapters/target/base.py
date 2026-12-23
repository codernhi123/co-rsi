# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Snapshot Target template for local execution and team-owned bridges."""

import math
import time
from abc import ABC, abstractmethod
from pathlib import Path

from corsi.contracts.benchmark import TargetResult
from corsi.substrate.configuration import fields
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore


class Target(ABC):
    """Common Target boundary for native execution and custom bridges."""

    @classmethod
    @abstractmethod
    def normalize_config(cls, config, *, base_dir):
        """Validate execution configuration without starting a backend."""

    @classmethod
    @abstractmethod
    def from_runtime(cls, config, runtime):
        """Bind an execution implementation to the prepared run."""

    @abstractmethod
    def execute(self, snapshot_id, task, *, timeout) -> TargetResult:
        """Return output, execution facts and optional score_receipt.

        Scores are proposals: the Benchmark validates and accepts them before
        they become official TaskScore metrics.
        """


class SnapshotTarget(Target):
    """Prepare candidate resources; subclasses own execution and remote cleanup.

    Implement run_candidate for either native local execution or a bridge to an
    external environment. The workspace is temporary: publish output artifacts
    before returning. A bridge must confirm remote termination on timeout;
    otherwise propagate ExecutionUncertain instead of allowing a blind retry.
    """

    execution_timeout = 120
    retry_safe = False

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(config, {})

    @classmethod
    def from_runtime(cls, config, runtime):
        return cls(runtime["directory"], config)

    def __init__(self, directory, config=None):
        self.directory = Path(directory)
        self.config = {} if config is None else dict(config)

    @staticmethod
    def include_resource(path):
        """Select execution resources, excluding unrelated snapshot context."""
        return True

    def execute(self, snapshot_id, task, *, timeout):
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
            raise TimeoutError("Target requires a finite positive timeout")
        started = time.monotonic()
        store = SnapshotStore(self.directory, FileRules(self.include_resource, "target"), create=False)
        with store.materialize_selected(snapshot_id, self.include_resource) as workspace:
            remaining = timeout - (time.monotonic() - started)
            if remaining <= 0:
                raise TimeoutError("Target deadline expired preparing candidate resources")
            result = dict(self.run_candidate(Path(workspace), snapshot_id, task, timeout=remaining))
            result.setdefault("elapsed", time.monotonic() - started)
            return result

    @abstractmethod
    def run_candidate(self, candidate, snapshot_id, task, *, timeout) -> TargetResult:
        """Return the existing Target receipt (status, output, optional artifacts).

        candidate contains the actual selected version, task contains public
        inputs and execution references, and timeout is the remaining budget.
        Return only after all owned execution has stopped, even on failure.
        """
