# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AppWorldEnvironment ownership, dual-token isolation and cleanup proofs without network."""

import asyncio
import json
import selectors
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from corsi.adapters.benchmark.appworld import environment
from corsi.adapters.benchmark.pinned_data import digest
from corsi.contracts.benchmark import Task
from corsi.substrate.process.supervision import ExecutionUncertain


class MemoryLoop(asyncio.SelectorEventLoop):
    """Only schedule in-memory futures: all process/HTTP boundaries below are substitutes."""

    def _make_self_pipe(self):
        pass

    def _close_self_pipe(self):
        pass

    def _write_to_self(self):
        pass


class MemorySelector(selectors.SelectSelector):
    def select(self, timeout=None):
        assert not self.get_map(), "This fixture must not hide real network I/O"
        time.sleep(timeout or 0)
        return []


@pytest.mark.parametrize("mode", ["success", "cancel", "uncertain"])
def test_environment_closes_world_before_cleaning_and_separates_tokens(tmp_path, monkeypatch, mode):
    async def scenario():
        done = asyncio.Event()
        processes = []
        shared_path = tmp_path / "public/appworld/shared.tar.gz"
        bundle_path = tmp_path / "public/appworld/aaa_1.tar.gz"
        shared_path.parent.mkdir(parents=True, exist_ok=True)
        shared_path.write_bytes(b"shared")
        bundle_path.write_bytes(b"bundle")
        shared_ref = dict(path="public/appworld/shared.tar.gz", sha256=digest(b"shared"))
        bundle_ref = dict(path="public/appworld/aaa_1.tar.gz", sha256=digest(b"bundle"))

        class Process:
            process = SimpleNamespace(returncode=0)
            state = dict(scope_closed=False)

            async def execute(self, command, payload, **options):
                self.request = json.loads(payload)
                processes.append(self)
                options["on_stdout"](b'{"endpoint":"http://127.0.0.1:1234"}\n')
                try:
                    await done.wait()
                finally:
                    if mode == "uncertain":
                        raise ExecutionUncertain("fixture cannot confirm termination")
                    self.state = dict(scope_closed=True)

        class Client:
            def __init__(self, **options):
                assert options["trust_env"] is False

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def post(self, url, **options):
                assert url.endswith("/finish") and options["json"] == {}
                request = processes[0].request
                assert options["headers"]["Authorization"] == "Bearer " + request["control_token"]
                (Path(request["root"]) / "state.tar.gz").write_bytes(b"state")
                done.set()
                return SimpleNamespace(
                    raise_for_status=lambda: None,
                    json=lambda: dict(
                        state_archive="state.tar.gz",
                        sha256=digest(b"state"),
                    ),
                )

        monkeypatch.setattr(environment, "ProcessRun", Process)
        monkeypatch.setattr(environment.httpx, "AsyncClient", Client)
        env = environment.AppWorldEnvironment.from_execution(
            dict(appworld_python=sys.executable, shared=shared_ref, conditions_id="cond"),
            directory=tmp_path,
            run_id="fixture",
        )
        task = Task("aaa_1", "cid", "train", {"prompt": "Task"})
        handle = await env.start(
            task,
            dict(bundle=bundle_ref),
            snapshot_id="snap",
            working_dir=tmp_path,
            deadline=time.time() + 10,
        )
        assert handle.endpoint.url == "http://127.0.0.1:1234/call"
        assert handle.endpoint.token == processes[0].request["execute_token"]
        assert handle.endpoint.token != processes[0].request["control_token"]
        root = Path(processes[0].request["root"])
        if mode == "success":
            artifact = await env.finish(task, snapshot_id="snap", archive_dir=tmp_path, deadline=time.time() + 10)
            assert artifact["sha256"] == digest(b"state")
            await env.close()
        elif mode == "cancel":
            await env.close()
        else:
            with pytest.raises(ExecutionUncertain):
                await env.close()
        assert root.exists() is (mode == "uncertain")
        if mode != "uncertain":
            assert processes[0].state["scope_closed"] is True

    with asyncio.Runner(loop_factory=lambda: MemoryLoop(selector=MemorySelector())) as scheduler:
        scheduler.run(scenario())
