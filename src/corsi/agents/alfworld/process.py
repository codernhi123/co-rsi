# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Use the same supervised interpreter for interactive execution and grading."""

import asyncio
import json
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

from corsi.agents.alfworld.tool import exchange
from corsi.agents.liteagent.runtime.process import _environment
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.process.supervision import ExecutionUncertain, ProcessRun, _wait_owned

from . import simulator


async def run_simulator(python, request, root, timeout, *, on_stdout=None):
    process = ProcessRun()
    stdout, _ = await process.execute(
        [python, "-I", "-B", str(Path(simulator.__file__).resolve())],
        json.dumps(request).encode(),
        cwd=root,
        env=dict(_environment(), ALFWORLD_DATA=str(root)),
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


@asynccontextmanager
async def session(python, game, root, timeout):
    ready = asyncio.get_running_loop().create_future()
    buffer = bytearray()

    def receive(chunk):
        if not ready.done():
            buffer.extend(chunk)
            if b"\n" in buffer:
                # A reader callback must keep draining until the supervisor reaps the child.
                ready.set_result(buffer.partition(b"\n")[0])

    token, control = secrets.token_hex(24), secrets.token_hex(24)
    request = dict(game=game, token=token, control=control)
    running = asyncio.create_task(run_simulator(python, request, root, timeout, on_stdout=receive))
    try:
        await asyncio.wait((ready, running), return_when=asyncio.FIRST_COMPLETED)
        if running.done():
            await running
            raise RuntimeError("ALFWorld exited before startup")
        try:
            info = load_json_strict(ready.result())
            port = info["port"]
            if type(port) is not int or not 1 <= port <= 65535 or not isinstance(info["initial"], dict):
                raise ValueError("Unexpected handshake fields")
        except (ValueError, TypeError, KeyError) as exc:
            raise RuntimeError("Invalid ALFWorld startup message") from exc
        (root / ".alfworld.json").write_text(json.dumps(dict(port=port, token=token)), encoding="utf-8")
        yield info
        await exchange(port, control)
        report = await asyncio.shield(running)
        if (root / ".alfworld-error").exists():
            raise RuntimeError("ALFWorld action channel failed")
        info["actions"] = simulator.validate_actions(report["actions"])
    except BaseException as primary:
        running.cancel()
        # Gather converts child cancellation to a result. A later caller cancellation
        # must wait for reaping, then propagate unless cleanup itself is uncertain.
        (outcome,), cancelled = await _wait_owned(asyncio.gather(running, return_exceptions=True))
        if isinstance(primary, ExecutionUncertain):
            raise
        if isinstance(outcome, ExecutionUncertain):
            raise outcome from primary
        if isinstance(outcome, Exception) and outcome is not primary:
            primary.add_note(f"ALFWorld simulator also failed: {type(outcome).__name__}")
        if cancelled is not None:
            raise cancelled from primary
        raise
    finally:
        ready.cancel()
