# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Benchmark-owned ALFWorld interactive environment implementing the generic protocol."""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

from corsi.adapters.benchmarks.pinned_data import digest, encode
from corsi.contracts.environment import EnvironmentHandle, InteractiveEnvironment, ToolCallEndpoint
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.storage._archive_storage import read_regular
from corsi.substrate.storage.archive import Archive

from . import process
from .benchmark import identity

ALFWORLD_TOOLS = (
    {
        "name": "alfworld_step",
        "description": "Apply one text action to the current household and observe the result. Stop when done.",
        "parameters": {
            "type": "object",
            "properties": {"action": {"type": "string", "maxLength": 512}},
            "required": ["action"],
            "additionalProperties": False,
        },
    },
)


class ALFWorldEnvironment(InteractiveEnvironment):
    """Run one verified TextWorld household game inside a supervised interpreter."""

    @classmethod
    def from_execution(cls, config, *, directory, run_id):
        python = config.get("python")
        if not isinstance(python, str) or not python:
            raise ValueError("ALFWorld execution requires a simulator python path")
        return cls(python=python, directory=Path(directory), run_id=str(run_id))

    def __init__(self, *, python: str, directory: Path, run_id: str) -> None:
        self.python = python
        self.directory = directory
        self.run_id = run_id
        self._session = None
        self._info = None
        self._closed = False

    @staticmethod
    def classify_infrastructure_error(exc: Exception) -> str:
        return f"EnvironmentInfrastructureError: ALFWorld: {type(exc).__name__}"

    async def start(self, task, env_input, *, snapshot_id, working_dir, deadline):
        ref = env_input.get("game")
        if not isinstance(ref, dict):
            raise ValueError("ALFWorld task requires a prepared game artifact reference")
        ref_path = ref.get("path")
        ref_sha = ref.get("sha256")
        if not isinstance(ref_path, str) or not isinstance(ref_sha, str):
            raise ValueError("ALFWorld game artifact reference requires path and sha256")
        payload = read_regular(self.directory, ref_path)
        if (
            digest(payload) != ref_sha
            or task.content_id != ref_sha
            or task.split != task.task_id.split(":")[0]
        ):
            raise ValueError("ALFWorld task identity mismatch")
        remaining = deadline - time.time()
        if remaining <= 0:
            raise TimeoutError("ALFWorld deadline expired before startup")
        game = load_json_strict(payload)
        self._session = process.ALFWorldSession(self.python, game, Path(working_dir), remaining)
        self._closed = False
        info = await self._session.start()
        self._info = info
        endpoint_url = info.get("endpoint")
        token = info.get("token")
        initial = info.get("initial")
        if not isinstance(endpoint_url, str) or not isinstance(token, str):
            raise RuntimeError("Invalid ALFWorld session startup info")
        endpoint = ToolCallEndpoint(
            url=f"{endpoint_url}/call",
            token=token,
            timeout=15.0,
            tools=ALFWORLD_TOOLS,
        )
        return EnvironmentHandle(
            endpoint=endpoint,
            prompt_addon=f"Initial observation:\n{json.dumps(initial)}",
        )

    async def finish(self, task, *, snapshot_id, archive_dir, deadline):
        if self._session is None or self._info is None:
            raise RuntimeError("ALFWorld session was not started")
        actions = await self._session.finish(timeout=max(0.001, min(15.0, deadline - time.time())))
        self._session = None
        self._closed = True
        receipt = dict(identity=identity(task, snapshot_id), actions=actions)
        archive = Archive(Path(archive_dir) / "target-outputs", self.run_id)
        ref = archive.write_artifact(f"{uuid.uuid4().hex}.json", encode(receipt))
        return dict(ref, path=f"target-outputs/{ref.get('path', '')}")

    async def close(self):
        if self._closed or self._session is None:
            return
        active = self._session
        self._session = None
        self._closed = True
        await active.close()
