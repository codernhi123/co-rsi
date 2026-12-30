# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise real supervisor sockets, ownership, cancellation and process cleanup."""

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import httpx
import pytest

from corsi.adapters.benchmark.scienceworld import data, simulator
from corsi.adapters.benchmark.scienceworld.environment import ScienceWorldEnvironment
from corsi.substrate.process.supervision import process_alive
from tests.support.scienceworld import lab_world as lab_world


def session(tmp_path):
    task = data.make_task("train", dict(family="boil", variation=0))
    env = ScienceWorldEnvironment.from_execution(dict(python=sys.executable), directory=tmp_path, run_id="run")
    return env, task


def start(env, task, root):
    return env.start(
        task, task.execution_input["environment"], snapshot_id="snapshot", working_dir=root, deadline=time.time() + 20,
    )


def test_only_supervisor_can_seal_actions_and_no_files_reach_candidate(tmp_path, lab_world):
    candidate = tmp_path / "candidate"
    candidate.mkdir()

    async def check():
        env, task = session(tmp_path)
        try:
            handle = await start(env, task, candidate)
            endpoint = handle.endpoint
            assert env.control not in json.dumps(endpoint.to_dict()) + handle.prompt_addon
            assert not list(candidate.iterdir())
            headers = {"Authorization": "Bearer " + endpoint.token}
            call = dict(name=simulator.TOOL, arguments=dict(action="heat sample"))
            async with httpx.AsyncClient(trust_env=False) as client:
                wrong = await client.post(endpoint.url, json=call)
                assert wrong.status_code == 403
                finish = endpoint.url.removesuffix("/call") + "/finish"
                unauthorized = await client.post(finish, headers=headers, json={})
                assert unauthorized.status_code == 403
                oversized = await client.post(endpoint.url, headers=headers, content=b"x" * 8193)
                assert oversized.status_code == 400
                reply = await client.post(endpoint.url, headers=headers, json=call)
                assert reply.status_code == 200
                state = json.loads(reply.json()["output"])
                assert state["steps"] == 1 and "score" not in state
            with pytest.raises(ValueError, match="Unbound"):
                await env.finish(task, snapshot_id="other", archive_dir=tmp_path, deadline=time.time() + 5)
            ref = await env.finish(task, snapshot_id="snapshot", archive_dir=tmp_path, deadline=time.time() + 5)
            sealed = json.loads((tmp_path / ref["path"]).read_bytes())
            assert sealed["actions"] == ["heat sample"] and sealed["identity"] == data.identity(task, "snapshot")
            assert not list(candidate.iterdir())
        finally:
            await env.close()

    asyncio.run(check())


def test_failed_simulator_cannot_publish_partial_receipt(tmp_path, lab_world):
    async def check():
        env, task = session(tmp_path)
        try:
            endpoint = (await start(env, task, tmp_path)).endpoint
            async with httpx.AsyncClient(trust_env=False) as client:
                response = await client.post(
                    endpoint.url, json=dict(name=simulator.TOOL, arguments=dict(action="disconnect")),
                    headers={"Authorization": "Bearer " + endpoint.token},
                )
            assert response.status_code == 500
            with pytest.raises(RuntimeError, match="ScienceWorld failed"):
                await env.running
            assert not (tmp_path / "target-outputs").exists()
        finally:
            await env.close()

    asyncio.run(check())


@pytest.mark.parametrize("corrupt", [False, True])
def test_cancelled_or_invalid_handshake_reaps_child(tmp_path, monkeypatch, corrupt):
    signal = tmp_path / "ready"
    script = tmp_path / "blocked.py"
    script.write_text(
        "import os, time\nfrom pathlib import Path\n"
        "assert 'OPENAI_API_KEY' not in os.environ\n"
        f"Path({str(signal)!r}).write_text(str(os.getpid()))\n"
        + ("print('[]', flush=True)\n" if corrupt else "")
        + "time.sleep(60)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(simulator, "__file__", str(script))
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-reach-child")

    async def check():
        env, task = session(tmp_path)
        starting = asyncio.create_task(start(env, task, tmp_path))
        try:
            async with asyncio.timeout(10):
                while not signal.exists() and not starting.done():
                    await asyncio.sleep(0.01)
                if not corrupt:
                    starting.cancel()
                with pytest.raises(ValueError if corrupt else asyncio.CancelledError):
                    await starting
        finally:
            await env.close()

    asyncio.run(check())
    pid = int(signal.read_text())
    assert pid != os.getpid() and not process_alive(pid)


@pytest.mark.parametrize("exit_limit, remaining", [(1, 15), (15, 1)])
def test_finish_bounds_exit_after_ack_and_reaps_child(tmp_path, lab_world, monkeypatch, exit_limit, remaining):
    entry = Path(simulator.__file__)
    marker = tmp_path / "closing"
    entry.write_text(
        "import atexit, os, time, pathlib\n"
        "@atexit.register\n"
        "def hang():\n"
        f"    pathlib.Path({str(marker)!r}).write_text(str(os.getpid()))\n"
        "    time.sleep(60)\n"
        + entry.read_text(),
        encoding="utf-8",
    )
    monkeypatch.setattr(ScienceWorldEnvironment, "exit_timeout", exit_limit)

    async def check():
        env, task = session(tmp_path)
        try:
            await start(env, task, tmp_path)
            async with asyncio.timeout(4):
                with pytest.raises(TimeoutError):
                    await env.finish(task, snapshot_id="snapshot", archive_dir=tmp_path, deadline=time.time() + remaining)
            assert marker.is_file()
            assert not (tmp_path / "target-outputs").exists()
        finally:
            await env.close()
        assert not process_alive(int(marker.read_text()))

    asyncio.run(check())
