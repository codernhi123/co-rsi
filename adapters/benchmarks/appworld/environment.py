# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Benchmark-owned AppWorld interactive environment implementing the generic protocol."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import shutil
import time
import uuid
from pathlib import Path
from tempfile import mkdtemp
from urllib.parse import urljoin

import httpx

from corsi.adapters.benchmarks.pinned_data import digest
from corsi.contracts.environment import EnvironmentHandle, InteractiveEnvironment, ToolCallEndpoint
from corsi.substrate.process.supervision import ExecutionUncertain, ProcessRun, minimal_environment
from corsi.substrate.storage._archive_storage import read_regular
from corsi.substrate.storage.archive import Archive

from . import session
from .data import VERSION

APPWORLD_TOOLS = (
    {
        "name": "appworld_execute",
        "description": "Execute Python in AppWorld. State persists across calls. Use print to inspect results.",
        "parameters": {
            "type": "object",
            "properties": {"code": {"type": "string"}},
            "required": ["code"],
            "additionalProperties": False,
        },
    },
)

PROMPT_ADDON = (
    "Call appworld_execute with Python code. State persists between calls. "
    "Start with print(apis.api_docs.show_app_descriptions()), then inspect app/API docs. "
    "Use apis.supervisor.complete_task when finished. Final text is not the task result."
)


def _environment():
    return minimal_environment()


class AppWorldEnvironment(InteractiveEnvironment):
    """Supervise a private single-task AppWorld process with dual-token isolation."""

    @classmethod
    def from_execution(cls, config, *, directory, run_id):
        required = ("appworld_python", "shared", "conditions_id")
        if any(key not in config for key in required):
            raise ValueError("AppWorld execution config missing required fields")
        world_options = dict(
            max_interactions=config.get("max_interactions", 1000),
            max_api_calls_per_interaction=config.get("max_api_calls_per_interaction", 1000),
            code_timeout=config.get("code_timeout", 60),
            output_chars=config.get("tool_output_chars", 32000),
        )
        return cls(
            python=config.get("appworld_python"),
            shared=config.get("shared"),
            conditions_id=config.get("conditions_id"),
            world_options=world_options,
            directory=Path(directory),
            run_id=str(run_id),
        )

    def __init__(self, *, python, shared, conditions_id, world_options, directory, run_id):
        self.python = python
        self.shared = shared
        self.conditions_id = conditions_id
        self.world_options = dict(world_options)
        self.directory = Path(directory)
        self.run_id = run_id
        self._world_root = None
        self._process = None
        self._running = None
        self._ready = None
        self._endpoint = None
        self._control_token = None
        self._closed = False

    @staticmethod
    def classify_infrastructure_error(exc: Exception) -> str:
        return f"EnvironmentInfrastructureError: AppWorld: {type(exc).__name__}"

    async def start(self, task, env_input, *, snapshot_id, working_dir, deadline):
        bundle_ref = env_input.get("bundle")
        if not isinstance(bundle_ref, dict):
            raise ValueError("AppWorld task requires a prepared bundle artifact reference")
        bundles = [self.shared, bundle_ref]
        resolved_bundles = []
        for ref in bundles:
            ref_path = ref.get("path") if isinstance(ref, dict) else None
            ref_sha = ref.get("sha256") if isinstance(ref, dict) else None
            if not isinstance(ref_path, str) or not isinstance(ref_sha, str):
                raise ValueError("AppWorld bundle reference requires path and sha256")
            if digest(read_regular(self.directory, ref_path)) != ref_sha:
                raise ValueError("Prepared AppWorld execution data changed")
            resolved_bundles.append(dict(path=str(self.directory / ref_path), sha256=ref_sha))
        remaining = deadline - time.time()
        if remaining <= 0:
            raise TimeoutError("AppWorld deadline expired before startup")
        execute_token = secrets.token_urlsafe(32)
        control_token = secrets.token_urlsafe(32)
        world_root = Path(mkdtemp(prefix="corsi-appworld-world-"))
        self._world_root = world_root
        self._control_token = control_token
        self._closed = False
        request = dict(
            bundles=resolved_bundles,
            identity=dict(
                snapshot_id=snapshot_id,
                task_id=task.task_id,
                content_id=task.content_id,
                repetition=task.repetition,
            ),
            conditions_id=self.conditions_id,
            seed=task.seed,
            root=str(world_root),
            version=VERSION,
            execute_token=execute_token,
            control_token=control_token,
            **self.world_options,
        )
        process = ProcessRun()
        self._process = process
        buffer = bytearray()
        ready = asyncio.get_running_loop().create_future()
        self._ready = ready

        def receive(chunk):
            buffer.extend(chunk)
            if b"\n" in buffer and not ready.done():
                try:
                    ready.set_result(json.loads(buffer.split(b"\n", 1)[0]))
                except ValueError as exc:
                    ready.set_exception(exc)

        self._running = asyncio.create_task(
            process.execute(
                [self.python, "-I", "-B", str(Path(session.__file__).resolve())],
                json.dumps(request).encode(),
                cwd=working_dir,
                env=_environment(),
                timeout=remaining,
                output_limit=1024 * 1024,
                fail_on_output_limit=True,
                on_stdout=receive,
            )
        )
        done, _ = await asyncio.wait((ready, self._running), timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
        if self._running in done:
            await self._running
            raise RuntimeError("AppWorld process exited before becoming ready")
        if not ready.done():
            raise TimeoutError("AppWorld startup timed out")
        ready_payload = ready.result()
        endpoint = ready_payload.get("endpoint") if isinstance(ready_payload, dict) else None
        if not isinstance(endpoint, str) or not endpoint:
            raise RuntimeError("Invalid AppWorld startup endpoint")
        self._endpoint = endpoint
        code_timeout = self.world_options.get("code_timeout", 60)
        call_timeout = min(code_timeout + 5, max(0.001, deadline - time.time()))
        return EnvironmentHandle(
            endpoint=ToolCallEndpoint(
                url=urljoin(endpoint, "/call"),
                token=execute_token,
                timeout=call_timeout,
                tools=APPWORLD_TOOLS,
            ),
            prompt_addon=PROMPT_ADDON,
        )

    async def finish(self, task, *, snapshot_id, archive_dir, deadline):
        del task, snapshot_id
        if self._endpoint is None or self._running is None or self._world_root is None:
            raise RuntimeError("AppWorld session was not started")
        async with httpx.AsyncClient(timeout=max(0.001, deadline - time.time()), trust_env=False) as client:
            response = await client.post(
                urljoin(self._endpoint, "/finish"),
                json={},
                headers={"Authorization": "Bearer " + self._control_token},
            )
            response.raise_for_status()
            exported = response.json()
        await self._running
        if self._process.process.returncode != 0:
            raise RuntimeError("AppWorld did not close successfully")
        state_archive = exported.get("state_archive") if isinstance(exported, dict) else None
        state_sha = exported.get("sha256") if isinstance(exported, dict) else None
        if not isinstance(state_archive, str) or not isinstance(state_sha, str):
            raise ValueError("Invalid AppWorld state export metadata")
        state = read_regular(self._world_root, state_archive)
        if digest(state) != state_sha:
            raise ValueError("AppWorld state export changed")
        archive = Archive(Path(archive_dir) / "target-outputs", self.run_id)
        ref = archive.write_artifact(f"{uuid.uuid4().hex}.tar.gz", state)
        return dict(ref, path=f"target-outputs/{ref.get('path', '')}")

    async def close(self):
        if self._closed:
            return
        self._closed = True
        running, ready, process, world_root = self._running, self._ready, self._process, self._world_root
        self._running = self._ready = self._process = self._world_root = None
        if running is not None:
            if not running.done():
                running.cancel()
            try:
                await running
            except asyncio.CancelledError:
                pass
            except ExecutionUncertain:
                raise
            except Exception:
                # Preserve any already recorded service or model failure.
                logging.getLogger(__name__).debug("Ignoring AppWorld runner error after close", exc_info=True)
        if ready is not None:
            ready.cancel()
        if world_root is not None and world_root.exists():
            if process is None or process.process is None or process.state.get("scope_closed"):
                shutil.rmtree(world_root)
            else:
                raise ExecutionUncertain(f"AppWorld environment cleanup unconfirmed: {world_root}")
