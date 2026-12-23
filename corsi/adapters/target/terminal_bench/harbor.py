# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Trusted command boundary for a pinned Terminal-Bench 2.0 Harbor trial."""

import os
import subprocess
import time
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory

from corsi.adapters.benchmark.pinned_data import encode
from corsi.adapters.benchmark.terminal_bench.benchmark import DATASET, SHA, binary_reward
from corsi.contracts.benchmark import AdapterError
from corsi.substrate.configuration import fields, number, text
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore

MAX_REWARD_BYTES = 4096
MAX_TRIAL_BYTES = 65536


class HarborBridgeTarget:
    """Run an operator-owned Harbor bridge, never a command from the candidate."""

    metering = "none"
    retry_safe = False
    execution_timeout = 1800
    grader_id = "terminal-bench-2:harbor-verifier:v1"

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        options = fields(config, {"timeout": 1800}, required=("bridge_command",))
        bridge = Path(text(options["bridge_command"], "bridge_command"))
        if not bridge.is_absolute():
            bridge = Path(base_dir) / bridge
        options["bridge_command"] = str(bridge.resolve())
        number(options["timeout"], "timeout")
        return options

    @classmethod
    def from_runtime(cls, config, runtime):
        conditions = runtime["conditions"]
        if conditions["grader_id"] != cls.grader_id or conditions["dataset"] != DATASET:
            raise ValueError("Terminal-Bench Target requires pinned 2.0 execution conditions")
        revision = conditions["revision"]
        if not isinstance(revision, str) or not SHA.fullmatch(revision):
            raise ValueError("Terminal-Bench Target requires a pinned dataset revision")
        source_kind = conditions.get("source_kind")
        if source_kind not in (None, "upstream-git", "hf-mirror"):
            raise ValueError("Terminal-Bench Target requires a known source kind")
        config = cls.normalize_config(config, base_dir=Path.cwd())
        return cls(runtime["directory"], runtime["run_id"], config, revision, source_kind)

    def __init__(self, directory, run_id, config, revision, source_kind=None):
        self.directory = Path(directory)
        self.run_id = run_id
        self.config = config
        self.revision = revision
        self.source_kind = source_kind
        self.execution_timeout = config["timeout"]

    def _run_bridge(self, request_path, output_dir, *, timeout):
        command = self.config["bridge_command"]
        if not Path(command).is_file() or not os.access(command, os.X_OK):
            raise AdapterError("Trusted Harbor bridge executable is missing", fatal=True)
        try:
            completed = subprocess.run(
                [command, str(request_path), str(output_dir)],
                cwd=output_dir, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                timeout=timeout, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise AdapterError("Harbor bridge failed or timed out", fatal=True) from exc
        if completed.returncode != 0:
            raise AdapterError("Harbor bridge did not complete the trial", fatal=True)

    def execute(self, snapshot_id, task, *, timeout):
        number(timeout, "timeout")
        started = time.monotonic()
        store = SnapshotStore(self.directory, FileRules(lambda _: True, "terminal-bench-candidate"), create=False)
        snapshot = store.load(snapshot_id)
        expected = dict(
            dataset=DATASET, revision=self.revision, task_id=task.task_id,
            content_id=task.content_id, repetition=task.repetition,
            snapshot_id=snapshot_id, status="completed",
        )
        if self.source_kind is not None:
            expected["source_kind"] = self.source_kind
        with store.materialize(snapshot) as candidate, TemporaryDirectory(prefix="corsi-terminal-bench-") as temp:
            output = Path(temp)
            request = dict(
                expected, candidate_dir=str(candidate), output_dir=str(output),
                timeout=min(timeout, self.execution_timeout),
            )
            request_path = output / "request.json"
            request_path.write_bytes(encode(request))
            self._run_bridge(request_path, output, timeout=request["timeout"])
            trial_path = output / "trial.json"
            if trial_path.is_symlink() or not trial_path.is_file() or trial_path.stat().st_size > MAX_TRIAL_BYTES:
                raise AdapterError("Harbor trial receipt missing or oversized", fatal=True)
            trial = load_json_strict(trial_path.read_bytes())
            if trial != expected:
                raise AdapterError("Harbor trial identity mismatch", fatal=True)
            reward_paths = [output / name for name in ("reward.json", "reward.txt")]
            present = [path for path in reward_paths if path.exists()]
            reward_error = "Harbor verifier must publish one bounded reward file"
            if len(present) != 1:
                raise AdapterError(reward_error, fatal=True)
            reward_path = present[0]
            if reward_path.is_symlink() or not reward_path.is_file() or reward_path.stat().st_size > MAX_REWARD_BYTES:
                raise AdapterError(reward_error, fatal=True)
            reward = reward_path.read_bytes()
            try:
                binary_reward(reward)
            except ValueError as exc:
                raise AdapterError("Harbor verifier reward is invalid", fatal=True) from exc
        archive = Archive(self.directory / "target-outputs", self.run_id)
        prefix = uuid.uuid4().hex
        reward_ref = archive.write_artifact(f"terminal-bench/{prefix}-reward", reward)
        receipt_ref = archive.write_artifact(f"terminal-bench/{prefix}-receipt.json", encode(expected))
        reward_ref = dict(reward_ref, path=f"target-outputs/{reward_ref['path']}")
        receipt_ref = dict(receipt_ref, path=f"target-outputs/{receipt_ref['path']}")
        return dict(status="completed", output=expected, artifacts=[reward_ref, receipt_ref],
                    result_artifacts={"harbor_reward": reward_ref, "harbor_receipt": receipt_ref},
                    elapsed=time.monotonic() - started)
