# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for A0 RunOwnerLease contracts and CORSI_HOME workspace registry."""

from __future__ import annotations

import json

import pytest

from corsi.application.home import (
    DEFAULT_WORKSPACE_ID,
    config_dir,
    corsi_home,
    default_runs_dir,
    ensure_corsi_home,
    list_run_roots,
    load_workspaces,
    make_workspace_id,
    register_workspace,
    unregister_workspace,
    workspaces_registry_path,
)
from corsi.contracts.run_lease import RESOLVED_RUN_STATUSES, ResolvedRunLiveness, RunOwnerLease
from corsi.substrate.process.process_scope import (
    format_proc_start_token,
    get_proc_start_token,
    get_process_group_id,
    verify_process_identity,
)
from corsi.substrate.storage.run_registry import (
    RECENT_RUNS_CAP,
    list_recent_runs,
    recent_runs_path,
    record_recent_run,
)

pytestmark = pytest.mark.unit


def test_run_owner_lease_round_trip_and_validation():
    lease = RunOwnerLease(
        pid=1234,
        pgid=1234,
        proc_start_token="linux:987654",
        entry_source="lab",
        execution_mode="os_light",
        started_at="2026-12-29T00:00:00+00:00",
        run_id="run-1",
        hostname="host-a",
    )
    restored = RunOwnerLease.from_dict(lease.to_dict())
    assert restored == lease

    liveness = ResolvedRunLiveness(
        status="running",
        lock_held=True,
        owner=lease,
        can_stop=True,
        can_resume=False,
    )
    encoded = liveness.to_dict()
    assert encoded["status"] == "running"
    assert encoded["owner"]["entry_source"] == "lab"

    with pytest.raises(ValueError, match="pid"):
        RunOwnerLease.from_dict({**lease.to_dict(), "pid": True})
    with pytest.raises(ValueError, match="entry_source"):
        RunOwnerLease.from_dict({**lease.to_dict(), "entry_source": "unknown"})
    with pytest.raises(ValueError, match="execution_mode"):
        RunOwnerLease.from_dict({**lease.to_dict(), "execution_mode": "docker"})
    assert "interrupted" not in RESOLVED_RUN_STATUSES
    with pytest.raises(ValueError, match="proc_start_token"):
        RunOwnerLease.from_dict({**lease.to_dict(), "proc_start_token": ""})


def test_corsi_home_env_override_and_ensure(tmp_path, monkeypatch):
    target_home = tmp_path / "custom-corsi-home"
    monkeypatch.setenv("CORSI_HOME", str(target_home))

    assert corsi_home() == target_home.resolve()
    assert config_dir() == (target_home / "config").resolve()
    assert default_runs_dir() == (target_home / "runs").resolve()
    assert workspaces_registry_path() == (target_home / "workspaces.json").resolve()

    created = ensure_corsi_home()
    assert created == target_home.resolve()
    assert config_dir().is_dir()
    assert default_runs_dir().is_dir()


def test_workspace_registry_crud_and_run_roots(tmp_path):
    home = tmp_path / "corsi-home"
    proj_a = tmp_path / "proj-alpha"
    proj_b = tmp_path / "proj-beta"
    proj_a.mkdir()
    proj_b.mkdir()

    initial = load_workspaces(home=home)
    assert len(initial) == 1
    assert initial[0]["id"] == DEFAULT_WORKSPACE_ID
    assert initial[0]["kind"] == "default"

    entry_a = register_workspace(proj_a, name="Alpha", home=home)
    assert entry_a["name"] == "Alpha"
    assert entry_a["kind"] == "project"
    assert entry_a["runs_dir"] == str((proj_a / "local_runs").resolve())

    # Re-register updates name & last_used_at without duplicating.
    entry_a2 = register_workspace(proj_a, name="Alpha Renamed", home=home)
    assert entry_a2["id"] == entry_a["id"]
    assert entry_a2["name"] == "Alpha Renamed"

    register_workspace(proj_b, home=home)
    listed = load_workspaces(home=home)
    assert [item["id"] for item in listed] == [
        DEFAULT_WORKSPACE_ID,
        entry_a["id"],
        register_workspace(proj_b, home=home)["id"],
    ]

    reg_data = json.loads(workspaces_registry_path(home).read_text(encoding="utf-8"))
    assert reg_data["schema_version"] == 1

    extra = proj_a / "local_runs"
    roots = list_run_roots(home=home, extra_roots=[extra, tmp_path / "other_runs"])
    runs_dirs = [item["runs_dir"] for item in roots]
    assert str(default_runs_dir(home)) in runs_dirs
    assert runs_dirs.count(str(extra.resolve())) == 1
    assert str((tmp_path / "other_runs").resolve()) in runs_dirs

    unregistered_proj = tmp_path / "proj-unregistered"
    unregistered_local_runs = unregistered_proj / "local_runs"
    roots_with_local = list_run_roots(home=home, extra_roots=[unregistered_local_runs])
    matched = next(item for item in roots_with_local if item["runs_dir"] == str(unregistered_local_runs.resolve()))
    assert matched["workspace_id"] == make_workspace_id(unregistered_proj.resolve())
    assert matched["workspace_name"] == "proj-unregistered"
    assert matched["workspace_path"] == str(unregistered_proj.resolve())

    assert unregister_workspace(DEFAULT_WORKSPACE_ID, home=home) is False
    assert unregister_workspace(entry_a["id"], home=home) is True
    assert unregister_workspace(entry_a["id"], home=home) is False
    assert all(item["id"] != entry_a["id"] for item in load_workspaces(home=home))


def test_register_workspace_rejects_missing_dir(tmp_path):
    with pytest.raises(ValueError, match="existing directory"):
        register_workspace(tmp_path / "does-not-exist", home=tmp_path / "home")


def test_recent_runs_registry_record_prune_and_cap(tmp_path):
    home = tmp_path / "corsi-home"
    run_one = tmp_path / "run-one"
    run_two = tmp_path / "run-two"
    run_one.mkdir()
    run_two.mkdir()
    (run_one / "archive.jsonl").write_text("", encoding="utf-8")
    (run_two / "run.lock").write_text("", encoding="utf-8")

    assert record_recent_run(run_one, home=home, entry_source="cli") is True
    assert record_recent_run(run_two, home=home, entry_source="lab") is True
    rows = list_recent_runs(home=home)
    assert [row["run_dir"] for row in rows] == [str(run_two.resolve()), str(run_one.resolve())]
    assert rows[0]["entry_source"] == "lab"
    assert recent_runs_path(home).is_file()

    # Delete run_one marker files so it is lazily pruned on next read/write.
    (run_one / "archive.jsonl").unlink()
    assert [row["run_dir"] for row in list_recent_runs(home=home, prune_missing=True)] == [str(run_two.resolve())]
    persisted = json.loads(recent_runs_path(home).read_text(encoding="utf-8"))
    assert len(persisted["runs"]) == 1

    # Verify cap enforcement at RECENT_RUNS_CAP.
    for idx in range(RECENT_RUNS_CAP + 5):
        candidate = tmp_path / f"cap-run-{idx}"
        candidate.mkdir()
        (candidate / "run.lock").write_text("", encoding="utf-8")
        assert record_recent_run(candidate, home=home, entry_source="cli") is True
    capped = list_recent_runs(home=home)
    assert len(capped) == RECENT_RUNS_CAP


def test_process_scope_token_helpers():
    import os

    from corsi.substrate.process.process_scope import _should_signal_process_group, process_identity_state

    assert format_proc_start_token("libproc", "123:456") == "libproc:123:456"
    token = get_proc_start_token(os.getpid())
    assert isinstance(token, str) and ":" in token
    assert verify_process_identity(os.getpid(), token) is True
    assert verify_process_identity(os.getpid(), "libproc:0:0") is False
    assert process_identity_state(os.getpid(), token) == "match"
    assert process_identity_state(os.getpid(), "libproc:0:0") == "mismatch"
    assert process_identity_state(-1, token) == "dead"
    assert get_process_group_id(os.getpid()) is not None
    assert get_proc_start_token(-1) is None
    assert get_proc_start_token(True) is None  # type: ignore[arg-type]
    # Non-group-leader must never trigger os.killpg even if pgid != caller pgid.
    assert _should_signal_process_group(os.getpid(), os.getpid() + 1) is False


def test_list_recent_runs_prune_missing_preserves_concurrent_record(tmp_path, monkeypatch):
    from pathlib import Path

    from corsi.application.home import _normalize_entry
    from corsi.substrate.storage import run_registry

    home = tmp_path / "corsi-home"
    stale_run = tmp_path / "stale-run"
    live_run = tmp_path / "live-run"
    new_run = tmp_path / "new-run"
    live_run.mkdir()
    new_run.mkdir()
    (live_run / "run.lock").write_text("", encoding="utf-8")
    (new_run / "run.lock").write_text("", encoding="utf-8")

    # Seed stale + live entries directly.
    reg_path = recent_runs_path(home)
    reg_path.parent.mkdir(parents=True, exist_ok=True)
    reg_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "runs": [
                    {"run_dir": str(stale_run.resolve()), "last_seen_at": "2026-01-01T00:00:00+00:00"},
                    {"run_dir": str(live_run.resolve()), "last_seen_at": "2026-01-02T00:00:00+00:00"},
                ],
            }
        ),
        encoding="utf-8",
    )

    real_read = run_registry._read_recent_raw
    injected = {"done": False}

    def read_with_interleaved_write(path):
        if not injected["done"]:
            injected["done"] = True
            # Verify we are already holding the file lock while reading by writing
            # directly as a simulated pre-lock arrival; lock prevents overwrite races.
            return [
                {"run_dir": str(new_run.resolve()), "last_seen_at": "2026-01-03T00:00:00+00:00"},
                *real_read(path),
            ]
        return real_read(path)

    monkeypatch.setattr(run_registry, "_read_recent_raw", read_with_interleaved_write)
    rows = list_recent_runs(home=home, prune_missing=True)
    assert [row["run_dir"] for row in rows] == [str(new_run.resolve()), str(live_run.resolve())]

    # _normalize_entry must gracefully drop entries whose path.resolve() raises OSError.
    orig_resolve = Path.resolve

    def fail_resolve(self, *args, **kwargs):
        if "bad-oserror-path" in str(self):
            raise OSError("boom")
        return orig_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", fail_resolve)
    assert _normalize_entry({"path": str(tmp_path / "bad-oserror-path")}) is None
