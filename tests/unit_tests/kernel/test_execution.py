# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Managed process lifecycle, termination and wire encoding."""

import subprocess
import sys

import pytest

from corsi.kernel.dispatch.worker import ExecutionUncertain, ProcessExecutor
from tests.unit_tests.kernel.runtime_scenarios import spec


def running(pid):
    from pathlib import Path

    if sys.platform == "win32":
        from corsi.substrate.process.supervision import process_alive

        return process_alive(pid)
    if sys.platform.startswith("linux"):
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()[0]
            return state != "Z"
        except FileNotFoundError:
            return False
    result = subprocess.run(["/bin/ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True)
    return bool(result.stdout.strip()) and not result.stdout.strip().startswith("Z")


class OfflinePolicyProbe:
    @staticmethod
    def current():
        from corsi.substrate.process.offline import is_offline

        return is_offline()


def test_managed_process_uses_its_own_runs_offline_policy(tmp_path, monkeypatch):
    from corsi.substrate.process.offline import OFFLINE_ENV, offline_policy

    monkeypatch.delenv(OFFLINE_ENV, raising=False)
    with offline_policy(True):
        offline = ProcessExecutor(tmp_path / "offline")
    online = ProcessExecutor(tmp_path / "online")
    probe = dict(module=__name__, name="OfflinePolicyProbe")
    with offline_policy(True):
        assert online.execute("policy", probe, "current", [], timeout=10)["value"] is False
    assert offline.execute("policy", probe, "current", [], timeout=10)["value"] is True


class StoreProbe:
    @staticmethod
    def current():
        import os

        return os.environ.get("CORSI_TEST_ARTIFACTS")


def test_executor_uses_artifact_binding_captured_at_creation(tmp_path, monkeypatch):
    from corsi.substrate.process.environment import bind_environment

    name = "CORSI_TEST_ARTIFACTS"
    monkeypatch.setenv(name, "host")
    with bind_environment({name: "run-a"}):
        executor = ProcessExecutor(tmp_path / "a")
    with bind_environment({name: None}):
        hidden = ProcessExecutor(tmp_path / "b")
    probe = dict(module=__name__, name="StoreProbe")
    assert executor.execute("store", probe, "current", [], timeout=10)["value"] == "run-a"
    assert hidden.execute("store", probe, "current", [], timeout=10)["value"] is None


@pytest.mark.parametrize("delay,status", [(60, "timeout"), (0, "completed")])
def test_process_group_ends_including_background_child(tmp_path, delay, status):
    executor = ProcessExecutor(tmp_path / "executions")
    log = tmp_path / "pids"
    # The deadline includes cold stage-process startup before the operator runs.
    result = executor.execute("call", spec("Operators", log), "background", [], timeout=8, kwargs={"delay": delay})
    assert result["status"] == ("completed" if status == "completed" else "failed")
    assert result["execution"]["termination_reason"] == status
    pids = [int(p) for p in log.read_text().split()]
    assert all(not running(pid) for pid in pids)
    assert executor.recover("call") == result


def test_unconfirmed_execution_blocks_new_work(tmp_path):
    import hashlib

    from filelock import lock_descriptor

    executor = ProcessExecutor(tmp_path)
    directory = tmp_path / hashlib.sha256(b"old").hexdigest()
    directory.mkdir()
    with (directory / "owner.lock").open("a+b") as lock:
        assert lock_descriptor(lock.fileno(), blocking=False)
        with pytest.raises(ExecutionUncertain, match="owns its lock"):
            executor.recover("old")
    with pytest.raises(ExecutionUncertain, match="not confirmed"):
        executor.recover("old")


def test_cancel_reaps_background_processes(tmp_path):
    executor = ProcessExecutor(tmp_path / "executions")
    log = tmp_path / "pids"
    result = executor.execute("cancel", spec("Operators", log), "background", [], timeout=5, cancelled=log.exists)
    assert result["cancelled"] and not result["retryable"]
    assert all(not running(int(pid)) for pid in log.read_text().split())


def test_wire_codec_escapes_tags_and_preserves_legacy_bytes():
    import base64
    import os

    from corsi.kernel.dispatch.worker import decode, encode

    value = {"$type": "Task", "$bytes": "literal", "$tuple": [1], "nested": {"$map": 4}}
    assert decode(encode(value)) == value
    data = os.urandom(8192)
    assert decode({"$bytes": base64.b64encode(data).decode()}) == data
    assert decode(encode(data)) == data
    assert decode(encode({"$buffer": "literal", "$wire_buffers": "literal"})) == {
        "$buffer": "literal",
        "$wire_buffers": "literal",
    }


@pytest.mark.skipif(sys.platform == "win32", reason="Legacy proofs refer to POSIX process ranges")
def test_legacy_completion_rechecked_without_rewriting_history(tmp_path):
    import json

    executor = ProcessExecutor(tmp_path / "executions")
    log = tmp_path / "pids"
    result = executor.execute("legacy", spec("Operators", log), "background", [], timeout=2, kwargs={"delay": 0})
    finished = next((tmp_path / "executions").glob("*/finished.json"))
    value = json.loads(finished.read_text())
    value.pop("termination")
    finished.write_text(json.dumps(value))
    before = finished.read_bytes()
    recovered = executor.recover("legacy")
    assert recovered == result
    assert finished.read_bytes() == before
    proof = json.loads((finished.parent / "termination-recheck.json").read_text())
    assert proof["confirmed"] and proof["historical"] is False


def test_invalid_new_proof_is_not_treated_as_legacy(current_execution_copy):
    import json

    executor, directory = current_execution_copy
    finished = directory / "finished.json"
    value = json.loads(finished.read_text())
    value["termination"]["empty_observations"] = 1
    finished.write_text(json.dumps(value))
    with pytest.raises(ExecutionUncertain, match="proof is incomplete"):
        executor.recover("current")
    assert not (finished.parent / "termination-recheck.json").exists()


@pytest.mark.parametrize(
    ("complete", "zombie", "allowed"),
    [(True, True, True), (True, False, False), (False, True, False)],
)
def test_signal_permission_error_requires_complete_empty_observation(monkeypatch, complete, zombie, allowed):
    from types import SimpleNamespace

    import corsi.substrate.execution.supervisor as execution

    def denied(*args):
        raise PermissionError("Group is not signalable")

    monkeypatch.setattr(execution.os, "killpg", denied)
    monkeypatch.setattr(
        execution,
        "ProcessProbe",
        lambda _c=complete, _z=zombie: SimpleNamespace(
            observe=lambda groups: dict(complete=_c, members=[dict(pid=123, zombie=_z)])
        ),
    )
    if allowed:
        execution._kill_group(123)
    else:
        with pytest.raises(PermissionError):
            execution._kill_group(123)


def test_confirm_empty_handles_signal_exit_race_and_live_denial(monkeypatch):
    import time
    from types import SimpleNamespace

    import corsi.substrate.process.process_scope as scope

    observations = []

    def observe(groups):
        observations.append(True)
        return dict(complete=True, members=[dict(pid=123, zombie=False)] if len(observations) <= 2 else [])

    def denied(*args):
        raise PermissionError("Exited while signal was sent")

    monkeypatch.setattr(scope.os, "killpg", denied)
    proof = scope.confirm_empty(
        {123},
        deadline=time.monotonic() + 1,
        terminate=True,
        probe=SimpleNamespace(backend="test", observe=observe),
    )
    assert proof["confirmed"] and proof["empty_observations"] == 2
    assert len(observations) == 4
    with pytest.raises(ExecutionUncertain, match="deadline"):
        scope.confirm_empty(
            {123},
            deadline=time.monotonic() + 0.05,
            terminate=True,
            probe=SimpleNamespace(
                backend="test",
                observe=lambda groups: dict(complete=True, members=[dict(pid=123, zombie=False)]),
            ),
        )


def test_large_shared_views_use_one_compressed_verified_buffer():
    import json

    from corsi.contracts.models import ScopeView
    from corsi.kernel.dispatch.worker import decode, encode

    knowledge = b"immutable SDK knowledge\n" * 100000
    source = (
        ScopeView("parent", {"context/sdk.md": knowledge}),
        ScopeView("child", {"context/sdk.md": knowledge, "project/op.cpp": b"changed"}),
    )
    wire = encode(source)
    assert len(wire["$wire_buffers"]) == 1
    assert len(json.dumps(wire)) < len(knowledge) // 20
    restored = decode(json.loads(json.dumps(wire)))
    assert restored == source
    assert restored[0].files["context/sdk.md"] is restored[1].files["context/sdk.md"]
    row = next(iter(wire["$wire_buffers"].values()))
    row["size"] -= 1
    with pytest.raises(ValueError):
        decode(wire)
