# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Execute candidate programs locally using the shared process supervisor."""

import asyncio
import hashlib
import json
import sys
import uuid

from corsi.adapters.target.base import SnapshotTarget
from corsi.substrate.configuration import ConfigurationError, fields, text
from corsi.substrate.process.environment import clean_child_environment
from corsi.substrate.process.supervision import ProcessRun


class LocalCommandTarget(SnapshotTarget):
    """Run argv in the candidate directory; send public task JSON on stdin."""

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        value = fields(config, {"command": [sys.executable, "run.py"]})
        command = value["command"]
        if not isinstance(command, list) or not command:
            raise ConfigurationError("command", "Expected a nonempty argument list")
        for argument in command:
            text(argument, "command")
        return value

    def __init__(self, directory, config=None):
        super().__init__(directory, self.normalize_config(config or {}, base_dir=None))

    def run_candidate(self, candidate, snapshot_id, task, *, timeout):
        payload = json.dumps(dict(
            snapshot_id=snapshot_id,
            task_id=task.task_id,
            content_id=task.content_id,
            repetition=task.repetition,
            seed=task.seed,
            public_input=task.public_input,
            execution_input=task.execution_input,
        ), ensure_ascii=False).encode("utf-8")
        process = ProcessRun()
        timed_out = False
        env = clean_child_environment(preserve_host_pythonpath=False)
        env["PYTHONIOENCODING"] = "utf-8"
        try:
            asyncio.run(process.execute(
                self.config["command"], payload, cwd=candidate,
                env=env, timeout=timeout,
                output_limit=4 * 1024 * 1024, fail_on_output_limit=True,
            ))
        except TimeoutError:
            timed_out = True
        stdout = process.stdout.decode("utf-8", errors="replace")
        stderr = process.stderr.decode("utf-8", errors="replace")
        data = json.dumps(dict(
            snapshot_id=snapshot_id, task_id=task.task_id, repetition=task.repetition,
            stdout=stdout, stderr=stderr, execution=process.state,
        ), ensure_ascii=False).encode("utf-8")
        relative = f"target-outputs/{uuid.uuid4().hex}.json"
        path = self.directory / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return dict(
            status="completed" if not timed_out and process.state["returncode"] == 0 else "failed",
            output=stdout.strip(),
            artifacts=[dict(path=relative, sha256=hashlib.sha256(data).hexdigest())],
        )
