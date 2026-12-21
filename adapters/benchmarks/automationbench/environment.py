"""Provide per-episode AutomationBench tools through the trusted LiteAgent bridge."""

import asyncio
import secrets
import time
import uuid
from pathlib import Path

import httpx

from corsi.adapters.benchmarks.pinned_data import digest, encode
from corsi.contracts.environment import EnvironmentHandle, InteractiveEnvironment, ToolCallEndpoint
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.process.supervision import ExecutionUncertain, _wait_owned
from corsi.substrate.storage._archive_storage import read_regular
from corsi.substrate.storage.archive import Archive

from .benchmark import episode_identity, validate_prompt
from .process import run_sidecar


def remaining_time(deadline):
    remaining = deadline - time.time()
    if remaining <= 0:
        raise TimeoutError("AutomationBench episode deadline expired")
    return remaining


class AutomationBenchEnvironment(InteractiveEnvironment):
    """Host-side supervisor for one isolated simulator world."""

    @classmethod
    def from_execution(cls, config, *, directory, run_id):
        return cls(config["python"], Path(directory), run_id)

    def __init__(self, python, directory, run_id):
        self.python = python
        self.directory = directory
        self.run_id = run_id
        self._running = None
        self._endpoint = None
        self._control_token = secrets.token_urlsafe(32)

    async def start(self, task, env_input, *, snapshot_id, working_dir, deadline):
        ref = env_input["task"]
        payload = read_regular(self.directory, ref["path"])
        if digest(payload) != ref["sha256"] or ref["sha256"] != task.content_id:
            raise ValueError("AutomationBench prepared task identity mismatch")
        row = load_json_strict(payload)
        validate_prompt(row["prompt"])
        if row["name"] != task.task_id or task.public_input["prompt"] != row["prompt"][1]["content"]:
            raise ValueError("AutomationBench public prompt changed")
        token = secrets.token_urlsafe(32)
        ready = asyncio.get_running_loop().create_future()
        buffer = bytearray()

        def on_stdout(chunk):
            if not ready.done():
                buffer.extend(chunk)
                if b"\n" in buffer:
                    ready.set_result(buffer.partition(b"\n")[0])

        timeout = remaining_time(deadline)
        self._running = asyncio.create_task(
            run_sidecar(
                self.python,
                "serve",
                dict(
                    row=row,
                    identity=episode_identity(task, snapshot_id),
                    execute_token=token,
                    control_token=self._control_token,
                ),
                timeout=timeout,
                cwd=working_dir,
                on_stdout=on_stdout,
            )
        )
        try:
            done, _ = await asyncio.wait((ready, self._running), timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if self._running in done:
                await self._running
                raise RuntimeError("AutomationBench exited before startup")
            if not ready.done():
                raise TimeoutError("AutomationBench startup timed out")
            info = load_json_strict(ready.result())
            port = info["port"]
            if type(port) is not int or not 0 < port <= 65535:
                raise ValueError("Invalid AutomationBench loopback port")
            self._endpoint = f"http://127.0.0.1:{port}"
            return EnvironmentHandle(
                endpoint=ToolCallEndpoint(
                    f"{self._endpoint}/call", token, min(30, remaining_time(deadline)), info["tools"]
                ),
                prompt_addon=row["prompt"][0]["content"],
            )
        finally:
            ready.cancel()

    async def finish(self, task, *, snapshot_id, archive_dir, deadline):
        if self._running is None or self._endpoint is None:
            raise RuntimeError("AutomationBench session was not started")
        async with httpx.AsyncClient(timeout=remaining_time(deadline), trust_env=False) as client:
            reply = await client.post(
                f"{self._endpoint}/finish", headers={"Authorization": f"Bearer {self._control_token}"}
            )
            reply.raise_for_status()
        result = await asyncio.shield(self._running)
        if result.keys() != {"world", "identity"} or result["identity"] != episode_identity(task, snapshot_id):
            raise ValueError("AutomationBench final state identity mismatch")
        archive = Archive(Path(archive_dir) / "target-outputs", self.run_id)
        ref = archive.write_artifact(f"{uuid.uuid4().hex}.json", encode(result))
        return dict(ref, path=f"target-outputs/{ref['path']}")

    async def close(self):
        running, self._running = self._running, None
        if running is None:
            return
        if not running.done():
            running.cancel()
        (outcome,), cancelled = await _wait_owned(asyncio.gather(running, return_exceptions=True))
        if isinstance(outcome, ExecutionUncertain):
            raise outcome
        if cancelled is not None:
            raise cancelled
