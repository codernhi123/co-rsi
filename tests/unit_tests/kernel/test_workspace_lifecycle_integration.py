# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Integration tests for V1 workspace leases, pre-release archiving, pinning, and read-only hardlinks."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from corsi.adapters.worker.agentic.workspace import scan_live
from corsi.adapters.worker.workspace.staging import ScopeSpec as WorkerScopeSpec
from corsi.adapters.worker.workspace.staging import edit_scoped
from corsi.contracts.models import FileState, ScopeSpec
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.harness.liteagent.resources.tools.files import TaskFiles
from corsi.kernel.assembly import _resumable_workspace_execution_ids, create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from corsi.kernel.state.versions import promote
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot
from tests.support.paths import PROJECT
from tests.unit_tests.orchestration.common.operators.optimize.test_managed_mutation import call_optimize

pytestmark = pytest.mark.unit


@pytest.mark.usefixtures("local_component_checks")
def test_kernel_workspace_lifecycle_pins_and_orphan_reconcile(recipe_config, tmp_path: Path) -> None:
    recipe_config["worker"] = None
    recipe_config["loop"]["budget"]["price_file"] = str(PROJECT / "corsi/substrate/model/model_prices.example.yaml")
    recipe_config["orchestrator"]["operators"]["optimize"] = {
        "module": "tests.support.workspace_edit",
        "name": "WorkspaceEdit",
        "config": {"fail_after_first": False},
        "workspace": {"max_operations": 4},
    }
    run_dir = tmp_path / "run"
    normalized = normalize_recipe(recipe_config, base_dir=tmp_path)

    with create_run(normalized, run_dir=run_dir) as run:
        kernel = run._kernel
        # Seed snapshot must be pinned on initialization.
        seed_pins = kernel.snapshots.pins.list_pins(target_kind="snapshot", run_id=kernel.archive.run_id)
        assert any(pin.target_id == run.root_id and pin.reason == "seed" for pin in seed_pins)

        # Formal evaluation pins the evaluated snapshot.
        kernel.evaluate("eval-seed", run.root_id, "val")
        eval_pins = kernel.snapshots.pins.list_pins(target_kind="snapshot", run_id=kernel.archive.run_id)
        assert any(
            pin.target_id == run.root_id and pin.reason == "evaluation" and pin.owner == "eval-seed"
            for pin in eval_pins
        )

        # Optimize uses one-step leased workspace and leaves workspaces/ empty after release.
        result = call_optimize(kernel, run.root_id)
        cand_id = result["snapshot_id"]
        assert cand_id is not None
        assert not list((kernel.archive.directory / "workspaces").iterdir())
        leases = kernel.snapshots.workspaces.list_leases()
        assert len(leases) == 1
        assert leases[0].state == "released"

        # Promotion pins the promoted candidate snapshot.
        promote(kernel, cand_id, "attempt-0:promote")
        promo_pins = kernel.snapshots.pins.list_pins(target_kind="snapshot", run_id=kernel.archive.run_id)
        assert any(pin.target_id == cand_id and pin.reason == "promoted" for pin in promo_pins)

        # Inject a dead orphan workspace with a diagnostic log before resuming.
        parent_snap = kernel.snapshots.load(run.root_id)
        orphan = kernel.snapshots.provision_workspace(
            parent_snap,
            kernel.scope,
            workspace_parent=kernel.archive.directory / "workspaces",
            execution_id="dead-exec-orphan",
        )
        (orphan.path / "worker.log").write_text("orphan-trace-line", encoding="utf-8")

    # Resuming reconciles executor first, then archives & cleans the dead orphan workspace.
    with resume_run(run_dir) as resumed:
        k2 = resumed._kernel
        assert not orphan.path.exists()
        assert not list((k2.archive.directory / "workspaces").iterdir())
        archived_log = k2.archive.directory / "workspace-artifacts" / orphan.lease.lease_id / "worker.log"
        assert archived_log.is_file()
        assert archived_log.read_text(encoding="utf-8") == "orphan-trace-line"
        reconciled_lease = k2.snapshots.workspaces.get_lease(orphan.lease.lease_id)
        assert reconciled_lease is not None and reconciled_lease.state == "abandoned"


def test_readonly_hardlink_allowed_while_writable_hardlink_rejected(tmp_path: Path) -> None:
    store = SnapshotStore(tmp_path / "run", FileRules(lambda _: True, "all"))
    snap = store.save(
        build_snapshot(
            {
                "editable.py": FileState(b"x = 1\n"),
                "readonly.txt": FileState(b"ref-content\n"),
            }
        )
    )
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"secret\n")

    # 1. LiteAgent TaskFiles allows 0o444 READONLY hardlink for reading, rejects modify and writable/editable hardlinks.
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    ro_backing = tmp_path / "ro_backing"
    ro_backing.write_bytes(b"ref-content\n")
    ro_backing.chmod(0o444)
    os.link(ro_backing, ws_dir / "readonly.txt")
    (ws_dir / "editable.py").write_bytes(b"x = 1\n")

    tf = TaskFiles(ws_dir, {"editable_globs": ["editable.py"], "readonly_globs": ["readonly.txt"]})
    assert tf.checked_path("readonly.txt", modify=False) == (ws_dir / "readonly.txt").resolve()

    os.link(outside, ws_dir / "bad_editable.py")
    with pytest.raises(ValueError, match="without hard links"):
        tf.checked_path("bad_editable.py", modify=False)

    # Writable hardlink even in readonly path must still be rejected.
    writable_ro_backing = tmp_path / "writable_ro_backing"
    writable_ro_backing.write_bytes(b"writable\n")
    os.link(writable_ro_backing, ws_dir / "readonly_writable.txt")
    tf2 = TaskFiles(ws_dir, {"editable_globs": ["editable.py"], "readonly_globs": ["readonly_writable.txt"]})
    with pytest.raises(ValueError, match="without hard links"):
        tf2.checked_path("readonly_writable.txt", modify=False)

    # 2. agentic/workspace scan_live allows 0o444 hardlink, rejects writable hardlink.
    live_ro = tmp_path / "live_ro"
    live_ro.mkdir()
    os.link(ro_backing, live_ro / "readonly.txt")
    assert scan_live(live_ro, 1024)["readonly.txt"] == b"ref-content\n"

    live_rw = tmp_path / "live_rw"
    live_rw.mkdir()
    os.link(outside, live_rw / "bad.txt")
    with pytest.raises(InvalidOperatorOutput, match="hard-linked"):
        scan_live(live_rw, 1024)

    # 3. staging.edit_scoped allows 0o444 hardlink in readonly_globs and succeeds.
    stage_checkout = tmp_path / "checkout"
    stage_checkout.mkdir()
    os.link(ro_backing, stage_checkout / "readonly.txt")
    (stage_checkout / "editable.py").write_bytes(b"x = 1\n")
    record = {"written_paths": [], "usage": type("U", (), {"usage_unknown": False})()}

    async def noop_invoke(stage: Path, instruction: str) -> None:
        (stage / "editable.py").write_bytes(b"x = 2\n")

    changed = asyncio.run(
        edit_scoped(
            stage_checkout,
            "edit",
            WorkerScopeSpec(["editable.py"], ["readonly.txt"], []),
            record,
            noop_invoke,
            lambda: (),
        )
    )
    assert changed == ["editable.py"]
    assert (stage_checkout / "editable.py").read_bytes() == b"x = 2\n"
    assert snap.snapshot_id  # keep snap used


def test_resumable_workspace_execution_ids_filtering(tmp_path: Path) -> None:
    from corsi.kernel.state.journal import Journal
    from corsi.substrate.storage.archive import Archive
    from corsi.substrate.storage.scope_guard import ScopeGuard

    run_dir = tmp_path / "run"
    run_id = "run-resume-filter"
    store = SnapshotStore(run_dir, FileRules(lambda _: True, "all"), run_id=run_id)
    archive = Archive(run_dir, run_id, snapshots={run_id: store})
    journal = Journal(archive)
    parent = store.save(build_snapshot({"a.py": FileState(b"a\n")}))
    scope = ScopeGuard(ScopeSpec(["a.py"], [], []))
    ws_root = run_dir / "workspaces"

    keep_exec = f"{run_id}:attempt-0:optimize:0"
    committed_exec = f"{run_id}:attempt-1:optimize:0"
    recovered_exec = f"{run_id}:attempt-2:optimize:0"
    missing_start_exec = f"{run_id}:attempt-3:optimize:0"

    keep_ws = store.provision_workspace(parent, scope, workspace_parent=ws_root, execution_id=keep_exec)
    committed_ws = store.provision_workspace(parent, scope, workspace_parent=ws_root, execution_id=committed_exec)
    recovered_ws = store.provision_workspace(parent, scope, workspace_parent=ws_root, execution_id=recovered_exec)
    store.provision_workspace(parent, scope, workspace_parent=ws_root, execution_id=missing_start_exec)

    journal.put("attempt-0:optimize:start:0", {"workspace": {"lease_id": keep_ws.lease.lease_id}})
    journal.put("attempt-1:optimize:start:0", {"workspace": {"lease_id": committed_ws.lease.lease_id}})
    journal.put("attempt-1:optimize", {"value": {}})
    journal.put("attempt-2:optimize:start:0", {"workspace": {"lease_id": recovered_ws.lease.lease_id}})
    journal.put("attempt-2:optimize:recovery:0", {"next_ordinal": 1})

    resumable = _resumable_workspace_execution_ids(journal, store, run_id)
    assert resumable == {keep_exec}
