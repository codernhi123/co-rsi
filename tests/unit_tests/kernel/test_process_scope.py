# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Termination proofs fail closed and distinguish pending from new admission."""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from corsi.kernel.evaluation.evaluator import ExecutionUncertain
from corsi.substrate.process.process_scope import (
    ProcessProbe,
    admission,
    close_admission,
    confirm_empty,
    register,
    write_record,
)


class SequenceProbe:
    backend = "fixture"

    def __init__(self, samples):
        self.samples = iter(samples)

    def observe(self, groups):
        return next(self.samples)


@pytest.mark.parametrize("error", [FileNotFoundError, ProcessLookupError])
def test_procfs_exit_during_stat_read_keeps_other_members_and_two_empty_proofs(monkeypatch, error):
    probe = object.__new__(ProcessProbe)
    probe.backend = "procfs"
    original_list, original_read = Path.iterdir, Path.read_text

    def listdir(path):
        return iter([Path("/proc/111"), Path("/proc/222")]) if path == Path("/proc") else original_list(path)

    def read(path, *args, **kwargs):
        if path == Path("/proc/111/stat"):
            raise error("Process exited after enumeration")
        if path == Path("/proc/222/stat"):
            fields = ["0"] * 20
            fields[0], fields[2], fields[19] = "S", "222", "start-222"
            return "222 (live member) " + " ".join(fields)
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "iterdir", listdir)
    monkeypatch.setattr(Path, "read_text", read)
    observation = probe.observe({111, 222})
    assert observation["complete"] and observation["members"] == [
        dict(pid=222, pgid=222, start="start-222", zombie=False)
    ]
    with pytest.raises(ExecutionUncertain, match="live members"):
        confirm_empty({222}, deadline=time.monotonic() + 1, probe=probe)
    proof = confirm_empty({111}, deadline=time.monotonic() + 1, probe=probe)
    assert proof["confirmed"] and proof["empty_observations"] == 2


def test_procfs_permission_error_still_blocks_closure(monkeypatch):
    probe = object.__new__(ProcessProbe)
    probe.backend = "procfs"
    monkeypatch.setattr(Path, "iterdir", lambda _: iter([Path("/proc/111")]))

    def denied(*args, **kwargs):
        raise PermissionError("Cannot inspect process")

    monkeypatch.setattr(Path, "read_text", denied)
    with pytest.raises(ExecutionUncertain, match="PermissionError"):
        confirm_empty({111}, deadline=time.monotonic() + 1, probe=probe)


def test_two_complete_empty_observations_required():
    empty = dict(complete=True, members=[])
    evidence = confirm_empty({123}, deadline=time.monotonic() + 1, probe=SequenceProbe([empty, empty]))
    assert evidence["observations"] == evidence["empty_observations"] == 2
    with pytest.raises(ExecutionUncertain, match="Incomplete"):
        confirm_empty(
            {123},
            deadline=time.monotonic() + 1,
            probe=SequenceProbe([empty, dict(complete=False, members=[])]),
        )


def test_observed_member_prevents_legacy_recovery():
    sample = dict(complete=True, members=[dict(pid=123, zombie=False)])
    with pytest.raises(ExecutionUncertain, match="live members"):
        confirm_empty({123}, deadline=time.monotonic() + 1, probe=SequenceProbe([sample]))


def test_closed_scope_rejects_new_launch_and_pending_blocks_success(tmp_path):
    with admission(tmp_path):
        write_record(tmp_path / "pending-one", dict(source="test"))
    with pytest.raises(ExecutionUncertain, match="In-flight|in-flight"):
        close_admission(tmp_path, time.monotonic() + 1)
    with pytest.raises(ExecutionUncertain, match="no longer accepts"):
        with admission(tmp_path):
            pytest.fail("Closed scope accepted a launch")
    assert (tmp_path / "pending-one").exists()


def test_native_observation_and_termination(tmp_path):
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        with admission(tmp_path):
            register(tmp_path, process.pid, source="test")
        rows = ProcessProbe().observe({process.pid})
        assert rows["complete"] and any(row["pid"] == process.pid for row in rows["members"])
        close_admission(tmp_path, time.monotonic() + 1)
        process.kill()
        process.wait(timeout=2)
        evidence = confirm_empty({process.pid}, deadline=time.monotonic() + 2)
        assert evidence["confirmed"] and evidence["direct_children_reaped"]
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()


def test_concurrent_native_launches_do_not_block_event_loop(tmp_path):
    import asyncio

    from corsi.substrate.process.supervision import ProcessRun

    async def exercise():
        async def call():
            run = ProcessRun()
            output, error = await run.execute(
                [sys.executable, "-c", 'print("ok")'],
                b"",
                cwd=tmp_path,
                env=dict(os.environ, CORSI_EXECUTION_SCOPES=str(tmp_path)),
                timeout=2,
            )
            assert output.strip() == b"ok" and not run.cleanup_error

        await asyncio.wait_for(asyncio.gather(call(), call(), call()), timeout=5)

    asyncio.run(exercise())
    close_admission(tmp_path, time.monotonic() + 1)
    assert not list(tmp_path.glob("pending-*"))


def test_reused_leader_identity_blocks_signalling(monkeypatch):
    called = []
    monkeypatch.setattr(os, "killpg", lambda *args: called.append(args))
    sample = dict(complete=True, members=[dict(pid=123, pgid=123, start="new", zombie=False)])
    with pytest.raises(ExecutionUncertain, match="reused"):
        confirm_empty(
            {123},
            deadline=time.monotonic() + 1,
            terminate=True,
            identities={123: "old"},
            probe=SequenceProbe([sample]),
        )
    assert not called
