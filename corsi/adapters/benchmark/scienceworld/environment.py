# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run the same pinned simulator for interaction, preparation and independent replay."""

import asyncio
import json
import secrets
import tempfile
import time
import uuid
from pathlib import Path

import httpx

from corsi.adapters.benchmark.pinned_data import encode
from corsi.contracts.environment import EnvironmentHandle, InteractiveEnvironment, ToolCallEndpoint
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.process.supervision import ExecutionUncertain, ProcessRun, _wait_owned, minimal_environment
from corsi.substrate.storage.archive import Archive

from . import simulator
from .data import identity, make_task

EPISODE = "scienceworld_episode"
TOOLS = (
    dict(
        name=simulator.TOOL,
        description="Perform one text action in ScienceWorld and observe its effect. Stop when done.",
        parameters=dict(
            type="object", properties=dict(action=dict(type="string", minLength=1, maxLength=512)),
            required=["action"], additionalProperties=False,
        ),
    ),
)


async def run_simulator(python, request, timeout, *, on_stdout=None):
    if timeout <= 0:
        raise TimeoutError("ScienceWorld deadline expired")
    process = ProcessRun()
    with tempfile.TemporaryDirectory(prefix="scienceworld-") as scratch:
        stdout, _ = await process.execute(
            [python, "-I", "-B", str(Path(simulator.__file__).resolve())], encode(request),
            cwd=scratch, env=minimal_environment(), timeout=timeout, output_limit=1024 * 1024,
            fail_on_output_limit=True, on_stdout=on_stdout,
        )
    lines = stdout.splitlines()
    if process.process.returncode or len(lines) != (2 if on_stdout else 1):
        raise RuntimeError("ScienceWorld failed. Check scienceworld_python and pinned simulator requirements")
    report = load_json_strict(lines[-1])
    if not isinstance(report, dict):
        raise ValueError("Invalid ScienceWorld simulator response")
    return report


class ScienceWorldEnvironment(InteractiveEnvironment):
    exit_timeout = 15

    @classmethod
    def from_execution(cls, config, *, directory, run_id):
        python = config.get("python")
        if not isinstance(python, str) or not Path(python).is_absolute():
            raise ValueError("ScienceWorld requires an absolute interpreter path")
        return cls(python, run_id)

    def __init__(self, python, run_id):
        self.python = python
        self.run_id = run_id
        self.control = secrets.token_hex(32)
        self.running = None
        self.session = None
        self.url = None

    async def start(self, task, env_input, *, snapshot_id, working_dir, deadline):
        expected = make_task(task.split, env_input)
        if self.session is not None or (task.task_id, task.content_id) != (expected.task_id, expected.content_id):
            raise ValueError("Invalid ScienceWorld session or game identity")
        self.session = identity(task, snapshot_id)
        token = secrets.token_hex(32)
        request = dict(game=env_input, token=token, control=self.control)
        ready = asyncio.get_running_loop().create_future()
        buffer = bytearray()

        def receive(chunk):
            if not ready.done():
                buffer.extend(chunk)
                if b"\n" in buffer:
                    ready.set_result(buffer.partition(b"\n")[0])

        self.running = asyncio.create_task(
            run_simulator(self.python, request, deadline - time.time(), on_stdout=receive)
        )
        try:
            await asyncio.wait((ready, self.running), return_when=asyncio.FIRST_COMPLETED)
            if self.running.done():
                await self.running
                raise RuntimeError("ScienceWorld exited before startup")
            handshake = load_json_strict(ready.result())
            if not isinstance(handshake, dict):
                raise ValueError("Expected a ScienceWorld startup object")
            port, initial = handshake.get("port"), handshake.get("initial")
            if type(port) is not int or not 0 < port < 65536:
                raise ValueError("Invalid ScienceWorld startup message")
            simulator.validate_view(initial)
            if initial.get("steps") != 0 or initial.get("done"):
                raise ValueError("ScienceWorld started in an unexpected state")
            self.url = f"http://127.0.0.1:{port}"
            return EnvironmentHandle(
                endpoint=ToolCallEndpoint(url=f"{self.url}/call", token=token, timeout=15, tools=TOOLS),
                prompt_addon="Initial observation\n" + json.dumps(initial),
            )
        except BaseException:
            await self.close()
            raise
        finally:
            ready.cancel()

    async def finish(self, task, *, snapshot_id, archive_dir, deadline):
        if self.url is None or self.running is None or self.session != identity(task, snapshot_id):
            raise ValueError("Unbound ScienceWorld session")
        remaining = deadline - time.time()
        if remaining <= 0:
            raise TimeoutError("ScienceWorld deadline expired before finish")
        async with httpx.AsyncClient(timeout=min(15, remaining), trust_env=False) as client:
            response = await client.post(
                f"{self.url}/finish", headers={"Authorization": "Bearer " + self.control}, content=b"{}",
            )
            response.raise_for_status()
        remaining = deadline - time.time()
        if remaining <= 0:
            raise TimeoutError("ScienceWorld deadline expired after finish acknowledgement")
        # The HTTP acknowledgement precedes JVM shutdown. close() owns cancellation and reaping.
        async with asyncio.timeout(min(self.exit_timeout, remaining)):
            receipt = await asyncio.shield(self.running)
        self.running = None
        archive = Archive(Path(archive_dir) / "target-outputs", self.run_id)
        artifact = archive.write_artifact(f"{uuid.uuid4().hex}.json", encode(dict(receipt, identity=self.session)))
        return dict(artifact, path=f"target-outputs/{artifact.get('path')}")

    async def close(self):
        running, self.running = self.running, None
        if running is None:
            return
        running.cancel()
        (outcome,), cancelled = await _wait_owned(asyncio.gather(running, return_exceptions=True))
        if isinstance(outcome, ExecutionUncertain):
            raise outcome
        if cancelled is not None:
            raise cancelled
