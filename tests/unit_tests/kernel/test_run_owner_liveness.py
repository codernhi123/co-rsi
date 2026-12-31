# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for cross-entry run ownership leases, liveness, and safe signaling."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from corsi.contracts.run_lease import RunOwnerLease
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.state.run import (
    FORMAT_FILE,
    OWNER_LEASE_FILE,
    _probe_lock_held,
    read_run_owner_lease,
    resolve_run_liveness,
    stop_run_verified,
)
from corsi.substrate.process.process_scope import (
    get_proc_start_token,
    verify_process_identity,
)
from corsi.substrate.storage.run_registry import list_recent_runs
from tests.support.recipe import resolve


def _linux_stat_line(pid: int, comm: str, state: str, starttime: int) -> str:
    # Fields after ") " start at field 3 (state); field 22 (starttime) is index 19.
    after_fields = [state] + ["0"] * 18 + [str(starttime)] + ["0"] * 5
    return f"{pid} ({comm}) {' '.join(after_fields)}\n"


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _write_archive_event(run_dir: Path, event: dict, *, trailing_newline: bool = True) -> None:
    archive_path = run_dir / "archive.jsonl"
    line = json.dumps({"sequence": 1, "event": event})
    if trailing_newline:
        line += "\n"
    with archive_path.open("a", encoding="utf-8") as handle:
        handle.write(line)


def _wait_for_file(path: Path, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            return
        time.sleep(0.02)
    raise AssertionError(f"Timed out waiting for marker file: {path}")


def _spawn_lock_holder(
    run_dir: Path,
    *,
    ignore_sigint: bool = False,
    ignore_sigterm: bool = False,
) -> tuple[subprocess.Popen[bytes], Path]:
    ready = run_dir / ".holder-ready"
    script = (
        "import json, os, signal, sys, time\n"
        "from pathlib import Path\n"
        "from filelock import lock_descriptor\n"
        "from corsi.contracts.run_lease import RunOwnerLease\n"
        "from corsi.substrate.process.process_scope import get_proc_start_token\n"
        "run_dir = Path(sys.argv[1])\n"
        "if sys.argv[2] == '1':\n"
        "    signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
        "if sys.argv[3] == '1':\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "lock = (run_dir / 'run.lock').open('a+b')\n"
        "assert lock_descriptor(lock.fileno(), blocking=False)\n"
        "pid = os.getpid()\n"
        "lease = RunOwnerLease(\n"
        "    pid=pid,\n"
        "    pgid=os.getpgrp(),\n"
        "    proc_start_token=get_proc_start_token(pid) or f'pid:{pid}',\n"
        "    entry_source='cli',\n"
        "    execution_mode='os_light',\n"
        "    started_at='2026-12-29T00:00:00+00:00',\n"
        ")\n"
        "(run_dir / 'run-owner.json').write_text(json.dumps(lease.to_dict()), encoding='utf-8')\n"
        "(run_dir / '.holder-ready').write_text('ok', encoding='utf-8')\n"
        "time.sleep(60)\n"
    )
    run_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(run_dir), "1" if ignore_sigint else "0", "1" if ignore_sigterm else "0"],
        start_new_session=(os.name == "posix"),
    )
    _wait_for_file(ready)
    return proc, ready


def _terminate_proc(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=3.0)
    except subprocess.TimeoutExpired:
        pass


@pytest.mark.unit
def test_probe_lock_held_uses_shared_lock_and_surfaces_unexpected_oserror(tmp_path, monkeypatch):
    import errno
    import fcntl

    lock_path = tmp_path / "run.lock"
    lock_path.write_bytes(b"")

    # Holding LOCK_SH concurrently must NOT report the lock as exclusively held.
    with lock_path.open("rb") as reader:
        fcntl.flock(reader.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        assert _probe_lock_held(lock_path) is False
        assert resolve_run_liveness(tmp_path).status == "failed"

    # Holding LOCK_EX must report lock held.
    with lock_path.open("r+b") as writer:
        fcntl.flock(writer.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert _probe_lock_held(lock_path) is True

    # Unexpected OSError (e.g. EBADF on NFS) must NOT be collapsed to False.
    def fail_ebadf(_fd, _op):
        raise OSError(errno.EBADF, "Bad file descriptor")

    monkeypatch.setattr(fcntl, "flock", fail_ebadf)
    assert _probe_lock_held(lock_path) is None
    liveness = resolve_run_liveness(tmp_path)
    assert liveness.status == "unobserved"
    assert liveness.lock_held is False
    assert liveness.can_stop is False
    assert liveness.can_resume is False
    assert liveness.reason == "lock_probe_failed"


@pytest.mark.unit
def test_cli_cancellation_traps_sigint_and_sigterm_and_restores_handlers():
    import threading

    from corsi.cli.main import _cancellation

    old_int = signal.getsignal(signal.SIGINT)
    old_term = signal.getsignal(signal.SIGTERM)
    with _cancellation() as cancelled:
        assert cancelled() is False
        os.kill(os.getpid(), signal.SIGTERM)
        assert cancelled() is True
    assert signal.getsignal(signal.SIGINT) == old_int
    assert signal.getsignal(signal.SIGTERM) == old_term

    # Non-main thread must not crash trying to register signal handlers.
    errors: list[BaseException] = []

    def worker():
        try:
            with _cancellation() as cancelled:
                assert cancelled() is False
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join(timeout=2.0)
    assert not errors


@pytest.mark.unit
@pytest.mark.usefixtures("local_component_checks")
def test_create_and_resume_run_write_owner_lease_without_conflict(recipe_config, tmp_path, monkeypatch):
    recipe = resolve(recipe_config, tmp_path)
    run_dir = tmp_path / "leased-run"
    corsi_home = tmp_path / "corsi-home"
    monkeypatch.setenv("CORSI_HOME", str(corsi_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setenv("CORSI_ENTRY_SOURCE", "lab")
    monkeypatch.setenv("CORSI_EXECUTION_MODE", "os_light")

    with create_run(recipe, run_dir=run_dir) as run:
        run_id = run.run_id
        lease = read_run_owner_lease(run_dir)
        assert lease is not None
        assert lease.pid == os.getpid()
        assert lease.entry_source == "lab"
        assert lease.execution_mode == "os_light"
        assert lease.run_id == run_id
        assert verify_process_identity(lease.pid, lease.proc_start_token)
        liveness = resolve_run_liveness(run_dir)
        assert liveness.status == "running"
        assert liveness.lock_held is True
        assert liveness.can_stop is True
        assert liveness.can_resume is False
        recent = list_recent_runs(home=corsi_home)
        assert any(entry["run_dir"] == str(run_dir.resolve()) and entry["entry_source"] == "lab" for entry in recent)

    # Reopening via resume_run updates the lease and accepts explicit overrides.
    assert (run_dir / OWNER_LEASE_FILE).is_file()
    with resume_run(run_dir, entry_source="mcp", execution_mode="sandbox"):
        resumed_lease = read_run_owner_lease(run_dir)
        assert resumed_lease is not None
        assert resumed_lease.entry_source == "mcp"
        assert resumed_lease.execution_mode == "sandbox"
        assert resumed_lease.run_id == run_id
    recent_after = list_recent_runs(home=corsi_home)
    assert any(
        entry["run_dir"] == str(run_dir.resolve()) and entry["entry_source"] == "mcp" for entry in recent_after
    )


@pytest.mark.unit
def test_detached_lock_holder_and_stop_sigint_sigterm_sigkill_escalation(tmp_path):
    # (a) Cooperative SIGINT child
    int_dir = tmp_path / "int-run"
    proc_int, _ = _spawn_lock_holder(int_dir, ignore_sigint=False, ignore_sigterm=False)
    try:
        live = resolve_run_liveness(int_dir)
        assert live.status == "running"
        assert live.lock_held is True
        assert live.can_stop is True
        assert live.owner is not None
        assert live.owner.pid == proc_int.pid

        stopped = stop_run_verified(int_dir, grace_seconds=3.0)
        assert stopped.lock_held is False
        assert stopped.status == "failed"
        assert stopped.reason == "process_exited_without_terminal_event"
        assert proc_int.wait(timeout=3.0) != 0
    finally:
        _terminate_proc(proc_int)

    # (b) SIGINT-ignoring child escalated to SIGTERM
    term_dir = tmp_path / "term-run"
    proc_term, _ = _spawn_lock_holder(term_dir, ignore_sigint=True, ignore_sigterm=False)
    try:
        stopped_term = stop_run_verified(term_dir, grace_seconds=1.0)
        assert stopped_term.lock_held is False
        assert proc_term.wait(timeout=3.0) == -signal.SIGTERM
    finally:
        _terminate_proc(proc_term)

    # (c) SIGINT- and SIGTERM-ignoring child escalated to SIGKILL
    kill_dir = tmp_path / "kill-run"
    proc_kill, _ = _spawn_lock_holder(kill_dir, ignore_sigint=True, ignore_sigterm=True)
    try:
        live = resolve_run_liveness(kill_dir)
        assert live.status == "running"
        assert live.lock_held is True
        assert live.can_stop is True

        stopped = stop_run_verified(kill_dir, grace_seconds=0.3)
        assert stopped.lock_held is False
        assert proc_kill.wait(timeout=3.0) == -signal.SIGKILL
    finally:
        _terminate_proc(proc_kill)


@pytest.mark.unit
def test_pid_reuse_guard_refuses_to_signal_mismatched_process(tmp_path):
    run_dir = tmp_path / "reuse-run"
    run_dir.mkdir()
    innocent = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=(os.name == "posix"),
    )
    lock_handle = (run_dir / "run.lock").open("a+b")
    try:
        from filelock import lock_descriptor

        assert lock_descriptor(lock_handle.fileno(), blocking=False)
        bogus_lease = RunOwnerLease(
            pid=innocent.pid,
            pgid=os.getpgid(innocent.pid),
            proc_start_token="darwin:WRONG-START-TOKEN",
            entry_source="cli",
            execution_mode="os_light",
            started_at="2026-12-29T00:00:00+00:00",
        )
        _write_json(run_dir / OWNER_LEASE_FILE, bogus_lease.to_dict())

        # Ensure the real token differs from the bogus one.
        assert get_proc_start_token(innocent.pid) != bogus_lease.proc_start_token

        liveness = resolve_run_liveness(run_dir)
        assert liveness.status == "running"
        assert liveness.lock_held is True
        assert liveness.can_stop is False
        assert liveness.reason == "lock_held_owner_unverified"

        result = stop_run_verified(run_dir, grace_seconds=0.2)
        assert result.lock_held is True
        assert result.can_stop is False
        assert result.reason == "pid_identity_mismatch"
        assert innocent.poll() is None, "Innocent sleeper must NOT be signaled on token mismatch"
    finally:
        lock_handle.close()
        _terminate_proc(innocent)


@pytest.mark.unit
def test_archive_outcome_mapping_and_incomplete_tail(tmp_path):
    # Missing directory -> unobserved
    missing = resolve_run_liveness(tmp_path / "missing")
    assert missing.status == "unobserved"
    assert missing.can_resume is False
    assert missing.can_stop is False

    # Completed via real CO-RSI runtime_recorded run:finished artifact
    completed_dir = tmp_path / "completed"
    completed_dir.mkdir()
    _write_json(completed_dir / FORMAT_FILE, {"schema_version": 1})
    rel = f"runtime/{hashlib.sha256(b'run:finished').hexdigest()}.json"
    _write_json(completed_dir / rel, {"status": "stopped", "reason": "attempt_limit"})
    _write_archive_event(
        completed_dir,
        {
            "kind": "runtime_recorded",
            "metadata": {"key": "run:finished"},
            "artifacts": [{"path": rel, "sha256": "0" * 64}],
        },
    )
    # Trailing partial line without newline must be ignored.
    with (completed_dir / "archive.jsonl").open("a", encoding="utf-8") as handle:
        handle.write('{"sequence": 2, "event": {"kind": "run_failed"')
    res_completed = resolve_run_liveness(completed_dir)
    assert res_completed.status == "completed"
    assert res_completed.lock_held is False
    assert res_completed.can_resume is False

    # Stopped via committed run:finished reason="cancelled" -> cannot resume once run:finished is committed
    stopped_dir = tmp_path / "stopped"
    stopped_dir.mkdir()
    _write_json(stopped_dir / FORMAT_FILE, {"schema_version": 1})
    _write_json(stopped_dir / rel, {"status": "stopped", "reason": "cancelled"})
    _write_archive_event(
        stopped_dir,
        {
            "kind": "runtime_recorded",
            "metadata": {"key": "run:finished"},
            "artifacts": [{"path": rel, "sha256": "0" * 64}],
        },
    )
    res_stopped = resolve_run_liveness(stopped_dir)
    assert res_stopped.status == "stopped"
    assert res_stopped.can_resume is False

    # Failed via committed run:finished reason="baseline_failed" -> cannot resume once run:finished is committed
    failed_dir = tmp_path / "failed"
    failed_dir.mkdir()
    _write_json(failed_dir / FORMAT_FILE, {"schema_version": 1})
    _write_json(failed_dir / rel, {"status": "stopped", "reason": "baseline_failed"})
    _write_archive_event(
        failed_dir,
        {
            "kind": "runtime_recorded",
            "metadata": {"key": "run:finished"},
            "artifacts": [{"path": rel, "sha256": "0" * 64}],
        },
    )
    res_failed = resolve_run_liveness(failed_dir)
    assert res_failed.status == "failed"
    assert res_failed.can_resume is False

    # Built-in NORMAL_ENDINGS (e.g. stream_finished, max_generation) -> completed
    normal_dir = tmp_path / "normal-ending"
    normal_dir.mkdir()
    _write_json(normal_dir / FORMAT_FILE, {"schema_version": 1})
    _write_json(normal_dir / rel, {"status": "stopped", "reason": "stream_finished"})
    res_normal = resolve_run_liveness(normal_dir)
    assert res_normal.status == "completed"
    assert res_normal.can_resume is False

    # External orchestrator.normal_endings from recipe:identity -> completed
    ext_dir = tmp_path / "external-normal-ending"
    ext_dir.mkdir()
    _write_json(ext_dir / FORMAT_FILE, {"schema_version": 1})
    id_rel = f"runtime/{hashlib.sha256(b'recipe:identity').hexdigest()}.json"
    _write_json(
        ext_dir / id_rel,
        {"run_id": "r-ext", "config": {"orchestrator": {"normal_endings": ["custom_done"]}}},
    )
    _write_json(ext_dir / rel, {"status": "stopped", "reason": "custom_done"})
    res_ext = resolve_run_liveness(ext_dir)
    assert res_ext.status == "completed"
    assert res_ext.can_resume is False

    # Unreconciled run:finished artifact with stopped reason -> stopped + can_resume=False
    unrec_stopped = tmp_path / "unreconciled-stopped"
    unrec_stopped.mkdir()
    _write_json(unrec_stopped / FORMAT_FILE, {"schema_version": 1})
    _write_json(unrec_stopped / rel, {"status": "stopped", "reason": "cancelled"})
    res_unrec = resolve_run_liveness(unrec_stopped)
    assert res_unrec.status == "stopped"
    assert res_unrec.can_resume is False

    # Missing terminal event, lock released, prepared runtime marker present -> failed + can_resume=True
    crashed_dir = tmp_path / "crashed"
    crashed_dir.mkdir()
    (crashed_dir / "run.lock").write_bytes(b"")
    _write_json(crashed_dir / FORMAT_FILE, {"schema_version": 1})
    _write_json(crashed_dir / "runtime" / "prepared.json", {"ok": True})
    res_crashed = resolve_run_liveness(crashed_dir)
    assert res_crashed.status == "failed"
    assert res_crashed.lock_held is False
    assert res_crashed.can_resume is True
    assert res_crashed.reason == "process_exited_without_terminal_event"


@pytest.mark.unit
def test_container_owner_liveness_and_stop_permission_denied(tmp_path, monkeypatch):
    from corsi.kernel.state import run as run_state

    # Container-mode owner with no host flock and no terminal event -> unobserved (never failed).
    container_dir = tmp_path / "container-run"
    container_dir.mkdir()
    (container_dir / "run.lock").write_bytes(b"")
    _write_json(container_dir / FORMAT_FILE, {"schema_version": 1})
    container_lease = RunOwnerLease(
        pid=1,
        pgid=1,
        proc_start_token="linux:1:1",
        entry_source="lab",
        execution_mode="container",
        started_at="2026-12-30T00:00:00+00:00",
        run_id="r-container",
        hostname="container-1",
    )
    _write_json(container_dir / OWNER_LEASE_FILE, container_lease.to_dict())
    res_unobserved = resolve_run_liveness(container_dir)
    assert res_unobserved.status == "unobserved"
    assert res_unobserved.lock_held is False
    assert res_unobserved.reason == "container_liveness_unverified"

    # stop_run_verified refuses host signalling for container-owned locked runs.
    monkeypatch.setattr(run_state, "_probe_lock_held", lambda _p: True)
    res_container_stop = stop_run_verified(container_dir)
    assert res_container_stop.status == "running"
    assert res_container_stop.can_stop is False
    assert res_container_stop.reason == "container_owned"

    # stop_run_verified maps PermissionError from signalling to permission_denied.
    host_dir = tmp_path / "host-perm-run"
    host_dir.mkdir()
    (host_dir / "run.lock").write_bytes(b"")
    host_lease = RunOwnerLease(
        pid=os.getpid(),
        pgid=os.getpid(),
        proc_start_token=get_proc_start_token(os.getpid()) or "test:1",
        entry_source="cli",
        execution_mode="os_light",
        started_at="2026-12-30T00:00:00+00:00",
        run_id="r-host",
        hostname="host-1",
    )
    _write_json(host_dir / OWNER_LEASE_FILE, host_lease.to_dict())

    def raise_perm(*_args, **_kwargs):
        raise PermissionError("not permitted")

    monkeypatch.setattr(run_state, "signal_process_group_verified", raise_perm)
    res_perm = stop_run_verified(host_dir, grace_seconds=0.05, poll_interval=0.01)
    assert res_perm.status == "running"
    assert res_perm.can_stop is False
    assert res_perm.reason == "permission_denied"
