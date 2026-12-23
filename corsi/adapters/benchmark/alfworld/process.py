# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Use the same supervised interpreter for interactive execution and grading."""

import asyncio
import json
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

import httpx

from corsi.substrate.json_io import load_json_strict
from corsi.substrate.process.supervision import (
    ExecutionUncertain,
    ProcessRun,
    _wait_owned,
    minimal_environment,
)

from . import simulator


async def run_simulator(python, request, root, timeout, *, on_stdout=None):
    process = ProcessRun()
    stdout, _ = await process.execute(
        [python, "-I", "-B", str(Path(simulator.__file__).resolve())],
        json.dumps(request).encode(),
        cwd=root,
        env=dict(minimal_environment(), ALFWORLD_DATA=str(root)),
        timeout=timeout,
        output_limit=1024 * 1024,
        fail_on_output_limit=True,
        on_stdout=on_stdout,
    )
    if process.process.returncode != 0 or not stdout.strip():
        raise RuntimeError("ALFWorld simulator failed; verify the pinned interpreter and game")
    try:
        report = load_json_strict(stdout.splitlines()[-1])
    except ValueError as exc:
        raise RuntimeError("Invalid ALFWorld simulator report") from exc
    if not isinstance(report, dict):
        raise RuntimeError("Expected ALFWorld simulator report object")
    return report


class ALFWorldSession:
    """Explicitly managed ALFWorld simulator session with dual-token isolation."""

    def __init__(self, python, game, root, timeout):
        self.python = python
        self.game = game
        self.root = root
        self.timeout = timeout
        self._token = secrets.token_hex(24)
        self._control = secrets.token_hex(24)
        self._running = None
        self._ready = None
        self._closed = False
        self.info = None

    async def start(self):
        ready = asyncio.get_running_loop().create_future()
        self._ready = ready
        buffer = bytearray()

        def receive(chunk):
            if not ready.done():
                buffer.extend(chunk)
                if b"\n" in buffer:
                    # A reader callback must keep draining until the supervisor reaps the child.
                    ready.set_result(buffer.partition(b"\n")[0])

        request = dict(game=self.game, token=self._token, control=self._control)
        running = asyncio.create_task(
            run_simulator(self.python, request, self.root, self.timeout, on_stdout=receive)
        )
        self._running = running
        try:
            await asyncio.wait((ready, running), return_when=asyncio.FIRST_COMPLETED)
            if running.done():
                await running
                raise RuntimeError("ALFWorld exited before startup")
            try:
                handshake = load_json_strict(ready.result())
                endpoint = handshake["endpoint"]
                if not isinstance(endpoint, str) or not endpoint.startswith("http://127.0.0.1:"):
                    raise ValueError("Unexpected handshake endpoint")
                if not isinstance(handshake["initial"], dict):
                    raise ValueError("Unexpected handshake initial state")
            except (ValueError, TypeError, KeyError) as exc:
                raise RuntimeError("Invalid ALFWorld startup message") from exc
            self.info = dict(endpoint=endpoint, token=self._token, initial=handshake["initial"])
            return self.info
        except BaseException:
            await self.close()
            raise

    async def finish(self, *, timeout=None):
        if self._running is None or self.info is None or self._closed:
            raise RuntimeError("ALFWorld session was not started")
        wait_timeout = max(0.001, min(self.timeout, 15.0) if timeout is None else timeout)
        async with httpx.AsyncClient(timeout=wait_timeout, trust_env=False) as client:
            response = await client.post(
                f"{self.info['endpoint']}/finish",
                json={},
                headers={"Authorization": f"Bearer {self._control}"},
            )
            response.raise_for_status()
        report = await asyncio.shield(self._running)
        actions = simulator.validate_actions(report["actions"])
        self.info["actions"] = actions
        self._closed = True
        if self._ready is not None:
            self._ready.cancel()
        return actions

    async def close(self, *, primary=None):
        if self._closed:
            return
        self._closed = True
        running, ready = self._running, self._ready
        self._running = self._ready = None
        try:
            if running is not None:
                if not running.done():
                    running.cancel()
                # Gather converts child cancellation to a result. A later caller cancellation
                # must wait for reaping, then propagate unless cleanup itself is uncertain.
                (outcome,), cancelled = await _wait_owned(asyncio.gather(running, return_exceptions=True))
                if isinstance(primary, ExecutionUncertain):
                    return
                if isinstance(outcome, ExecutionUncertain):
                    if primary is not None:
                        raise outcome from primary
                    raise outcome
                if isinstance(outcome, Exception) and primary is not None and outcome is not primary:
                    primary.add_note(f"ALFWorld simulator also failed: {type(outcome).__name__}")
                if cancelled is not None:
                    if primary is not None:
                        raise cancelled from primary
                    raise cancelled
        finally:
            if ready is not None:
                ready.cancel()


@asynccontextmanager
async def session(python, game, root, timeout):
    active = ALFWorldSession(python, game, root, timeout)
    info = await active.start()
    try:
        yield info
        await active.finish()
    except BaseException as primary:
        await active.close(primary=primary)
        raise
