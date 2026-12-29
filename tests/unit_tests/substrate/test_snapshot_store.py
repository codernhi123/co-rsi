# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""S_02 acceptance using real files and injected storage failure points."""

import hashlib
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from corsi.contracts.models import FileChange, FileState, ScopeSpec
from corsi.substrate.storage import snapshot_manifest, workspace_manager
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.storage.snapshot_store import (
    CandidateDirectory,
    FileRules,
    ScopeViolation,
    SnapshotError,
    SnapshotStore,
    actual_diff,
    build_snapshot,
    format_diff,
)

pytestmark = pytest.mark.unit


def all_files(path):
    return True


scope = ScopeGuard(
    ScopeSpec(
        editable_globs=("src/**", ".gitignore"),
        readonly_globs=("reference.txt",),
        no_access_globs=("no_access.bin",),
    )
)


@pytest.fixture
def store(tmp_path):
    return SnapshotStore(tmp_path / "store", FileRules(all_files, "all selected files"))


@pytest.fixture
def parent(store):
    return store.save(
        build_snapshot(
            {
                "src/operator.py": FileState(b"def solve():\r\n    return 1\r\n"),
                "src/run.sh": FileState(b"#!/bin/sh\necho hello\n", True),
                "reference.txt": FileState("参考内容\n".encode()),
                "no_access.bin": FileState(b"\x00\xff\x10"),
                "hidden.dat": FileState(b"hidden bytes"),
            }
        )
    )


def records(store):
    return sorted(path.name for path in store.directory.glob("*.json"))


def test_capture_order_and_nonidentity_permissions_do_not_change_id(store, tmp_path):
    source = tmp_path / "seed"
    source.mkdir()
    (source / "a").write_bytes(b"a\r\n \n")
    (source / "b").write_bytes(b"\xff\x00")
    first = store.capture(source, ["a", "b"])
    (source / "a").chmod(0o444)
    os.utime(source / "a", (1, 1))
    second = store.capture(source, ["b", "a"])
    assert first == second
    assert first.parent_id is None
    assert first.root_id == first.snapshot_id
    assert len(records(store)) == 1


def test_root_identity_matches_an_independently_encoded_hash():
    payload = b"\x00\xff"
    snapshot = build_snapshot({"é.txt": FileState(payload, True)})
    file_sha = hashlib.sha256(payload).hexdigest()
    canonical = (
        f'{{"files":{{"é.txt":{{"executable":true,"sha256":"{file_sha}","size":2}}}},'
        f'"parent_id":null,"schema_version":1}}'
    )
    assert snapshot.snapshot_id == hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def test_successor_identity_includes_parent_and_inherited_root(parent):
    different_parent = build_snapshot({"other": FileState(b"other")})
    same_files = {"result": FileState(b"identical")}
    first = build_snapshot(same_files, parent=parent)
    second = build_snapshot(same_files, parent=different_parent)
    assert first.snapshot_id != second.snapshot_id
    assert (first.parent_id, first.root_id) == (parent.snapshot_id, parent.root_id)
    assert (second.parent_id, second.root_id) == (
        different_parent.snapshot_id,
        different_parent.root_id,
    )
    third = build_snapshot(same_files, parent=first)
    assert third.parent_id == first.snapshot_id
    assert third.root_id == parent.root_id
    assert third.snapshot_id not in (first.snapshot_id, second.snapshot_id)


def test_snapshot_owns_immutable_file_mapping():
    files = {"a": FileState(b"original")}
    snapshot = build_snapshot(files)
    files["a"] = FileState(b"new")
    assert snapshot.files["a"].content == b"original"
    with pytest.raises(TypeError):
        snapshot.files["a"] = FileState(b"replacement")


def test_bytes_and_executable_flags_survive_load_and_materialization(store, parent):
    loaded = store.load(parent.snapshot_id)
    with store.materialize(loaded) as root:
        assert set(path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()) == set(parent.files)
        for name, state in parent.files.items():
            path = root / name
            assert path.read_bytes() == state.content
            assert bool(path.stat().st_mode & 0o111) == state.executable
        (root / "src/operator.py").write_bytes(b"changed")
        assert store.load(parent.snapshot_id) == parent
    assert not root.exists()


def test_each_materialization_has_an_independent_directory(store, parent):
    with store.materialize(parent) as first, store.materialize(parent) as second:
        assert first != second
        (first / "hidden.dat").unlink()
        assert (second / "hidden.dat").read_bytes() == b"hidden bytes"


def test_child_load_is_self_contained_without_parent_files(store, parent):
    child = store.save(build_snapshot({"only": FileState(b"complete")}, parent=parent))
    (store.directory / f"{parent.snapshot_id}.json").unlink()
    assert store.load(child.snapshot_id) == child
    with store.materialize(child) as root:
        assert (root / "only").read_bytes() == b"complete"


def test_repeated_and_concurrent_save_reuse_valid_snapshot(store, parent):
    destination = store.directory / f"{parent.snapshot_id}.json"
    before = destination.stat()
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(item == parent for item in pool.map(store.save, [parent] * 12))
    after = destination.stat()
    assert (before.st_ino, before.st_mtime_ns) == (after.st_ino, after.st_mtime_ns)
    assert records(store) == [destination.name]
    assert not list(store.directory.glob(".snapshot-*"))


def test_concurrent_first_publication_has_one_valid_result(store):
    snapshot = build_snapshot({"file": FileState(b"content")})
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(item == snapshot for item in pool.map(store.save, [snapshot] * 12))
    assert store.load(snapshot.snapshot_id) == snapshot
    assert records(store) == [f"{snapshot.snapshot_id}.json"]


@pytest.mark.parametrize("failure_point", ["fsync", "link"])
def test_interrupted_save_never_publishes_a_partial_snapshot(store, monkeypatch, failure_point):
    snapshot = build_snapshot({"file": FileState(b"content")})

    def interrupt(*args, **kwargs):
        raise OSError("injected storage failure")

    with monkeypatch.context() as patch:
        patch.setattr(snapshot_manifest.os, failure_point, interrupt)
        with pytest.raises(SnapshotError, match="Cannot save"):
            store.save(snapshot)
    assert not records(store)
    assert not list(store.directory.glob(".snapshot-*"))
    assert store.save(snapshot) == snapshot


@pytest.mark.parametrize("point", ["fsync", "link"])
def test_process_exit_during_publication_never_exposes_partial_json(store, point):
    script = """
import os
import sys
from pathlib import Path
from corsi.contracts.models import FileState
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot

store = SnapshotStore(Path(sys.argv[1]), FileRules(lambda path: True, "all"))
store.cas.put_bytes(b"content")
original = getattr(os, sys.argv[2])
def exit_after_operation(*args, **kwargs):
    original(*args, **kwargs)
    os._exit(23)
setattr(os, sys.argv[2], exit_after_operation)
store.save(build_snapshot({"file": FileState(b"content")}))
"""
    completed = subprocess.run(
        [sys.executable, "-c", script, str(store.directory.parent), point],
        capture_output=True,
        timeout=10,
    )
    assert completed.returncode == 23, completed.stderr.decode()
    snapshot = build_snapshot({"file": FileState(b"content")})
    if point == "fsync":
        assert not records(store)
        with pytest.raises(SnapshotError, match="Cannot load"):
            store.load(snapshot.snapshot_id)
    else:
        assert store.load(snapshot.snapshot_id) == snapshot
    assert len(list(store.directory.glob(".snapshot-*"))) == 1


def test_corrupt_existing_file_is_not_overwritten(store, parent):
    path = store.directory / f"{parent.snapshot_id}.json"
    path.write_bytes(b"corrupted")
    with pytest.raises(SnapshotError):
        store.save(parent)
    assert path.read_bytes() == b"corrupted"
    assert not list(store.directory.glob(".snapshot-*"))


def test_load_ignores_json_layout_and_object_order(store, parent):
    path = store.directory / f"{parent.snapshot_id}.json"
    data = json.loads(path.read_bytes())
    data["files"] = dict(reversed(list(data["files"].items())))
    path.write_text(json.dumps(data, indent=4))
    assert store.load(parent.snapshot_id) == parent


@pytest.mark.parametrize("identifier", ["../outside", "", "a" * 63, "G" * 64])
def test_invalid_identifiers_cannot_address_arbitrary_files(store, identifier):
    with pytest.raises(SnapshotError, match="identifier"):
        store.load(identifier)


@pytest.mark.parametrize(
    "change",
    [
        {"schema_version": 2},
        {"snapshot_id": "0" * 64},
        {"extra": "unrecognized"},
        {"files": {"../outside": {"sha256": "0" * 64, "size": 1, "executable": False}}},
    ],
)
def test_load_rejects_malformed_or_tampered_records(store, parent, change):
    path = store.directory / f"{parent.snapshot_id}.json"
    original = path.read_bytes()
    data = json.loads(original)
    data.update(change)
    path.write_text(json.dumps(data))
    with pytest.raises(SnapshotError):
        store.load(parent.snapshot_id)
    path.write_bytes(original)


def test_load_rejects_v0_base64_snapshot_format(store):
    legacy_id = "a" * 64
    legacy_payload = {
        "snapshot_id": legacy_id,
        "parent_id": None,
        "root_id": legacy_id,
        "files": {"a.txt": {"content": "YQ==", "executable": False}},
    }
    (store.directory / f"{legacy_id}.json").write_text(json.dumps(legacy_payload), encoding="utf-8")
    with pytest.raises(SnapshotError):
        store.load(legacy_id)


def test_load_rejects_valid_record_under_wrong_filename(store, parent):
    raw = (store.directory / f"{parent.snapshot_id}.json").read_bytes()
    (store.directory / f"{'0' * 64}.json").write_bytes(raw)
    with pytest.raises(SnapshotError, match="filename"):
        store.load("0" * 64)


def test_load_rejects_duplicate_json_keys(store, parent):
    path = store.directory / f"{parent.snapshot_id}.json"
    raw = path.read_text()
    path.write_text('{"parent_id":null,' + raw[1:])
    with pytest.raises(SnapshotError, match="Duplicate"):
        store.load(parent.snapshot_id)


@pytest.mark.parametrize("name", ["/absolute", "../parent", "a/../../parent", "a\\b", "a//b"])
def test_capture_rejects_unsafe_paths(store, tmp_path, name):
    with pytest.raises(SnapshotError, match="capture"):
        store.capture(tmp_path, [name])


@pytest.mark.parametrize("kind", ["file", "ancestor", "root"])
def test_capture_refuses_selected_symlinks_without_reading_target(store, tmp_path, kind):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_bytes(b"never capture")
    source = tmp_path / f"source-{kind}"
    if kind == "root":
        source.symlink_to(outside, target_is_directory=True)
        paths = ["secret"]
    else:
        source.mkdir()
        if kind == "file":
            (source / "link").symlink_to(outside / "secret")
            paths = ["link"]
        else:
            (source / "link").symlink_to(outside, target_is_directory=True)
            paths = ["link/secret"]
    with pytest.raises(SnapshotError, match="symlinks"):
        store.capture(source, paths)
    assert not records(store)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO creation is unavailable")
def test_capture_rejects_special_files_without_blocking(store, tmp_path):
    os.mkfifo(tmp_path / "pipe")
    with pytest.raises(SnapshotError, match="regular file"):
        store.capture(tmp_path, ["pipe"])


def test_initial_capture_filters_caches_without_deleting_source(store, tmp_path):
    (tmp_path / "source.py").write_bytes(b"source")
    (tmp_path / "cached.pyc").write_bytes(b"bytecode")
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__/strange.txt").write_bytes(b"cache content")
    snapshot = store.capture(tmp_path, ["source.py", "cached.pyc", "__pycache__/strange.txt"])
    assert set(snapshot.files) == {"source.py"}
    assert (tmp_path / "cached.pyc").exists()
    assert (tmp_path / "__pycache__/strange.txt").exists()


def test_empty_capture_reports_source_and_managed_rules(tmp_path):
    store = SnapshotStore(tmp_path / "store", FileRules(lambda path: False, "src selection"))
    with pytest.raises(SnapshotError, match="src selection") as error:
        store.capture(tmp_path, ["unselected"])
    assert str(tmp_path) in str(error.value)


def test_custom_exclusion_applies_to_directories_and_initial_capture(tmp_path):
    store = SnapshotStore(tmp_path / "store", FileRules(all_files, "all", exclude=lambda path: path == "generated"))
    (tmp_path / "source").write_bytes(b"source")
    snapshot = store.capture(tmp_path, ["source", "generated/missing.file"])
    assert set(snapshot.files) == {"source"}


@pytest.mark.parametrize("blocked_name", ["no_access.bin", "hidden.dat"])
def test_edit_view_hides_files_and_makes_readonly_read_only(store, parent, blocked_name):
    view = store.view(parent, scope)
    assert set(view.files) == {"src/operator.py", "src/run.sh", "reference.txt"}
    with store.edit(parent, scope) as workspace:
        assert set(workspace.list_paths()) == set(view.files)
        assert not (workspace.path / "no_access.bin").exists()
        assert not (workspace.path / "hidden.dat").exists()
        assert not (workspace.path / "reference.txt").stat().st_mode & 0o222
        assert (workspace.path / "src/run.sh").stat().st_mode & 0o111
        assert workspace.read_bytes("reference.txt") == parent.files["reference.txt"].content
        with pytest.raises(ScopeViolation):
            workspace.read_bytes(blocked_name)


def test_candidate_records_real_add_modify_delete_and_preserves_hidden_files(store, parent):
    with store.edit(parent, scope) as workspace:
        workspace.write_bytes("src/operator.py", b"optimized")
        workspace.write_bytes("src/new.bin", b"\xff\x00")
        workspace.delete("src/run.sh")
        result = store.create_candidate(parent, workspace)
    assert not result.no_change
    assert result.diff == (
        FileChange("src/new.bin", "added"),
        FileChange("src/operator.py", "modified"),
        FileChange("src/run.sh", "deleted"),
    )
    child = result.snapshot
    assert child.parent_id == parent.snapshot_id
    assert child.root_id == parent.root_id
    assert child.files["src/operator.py"].content == b"optimized"
    assert "src/run.sh" not in child.files
    for name in ("no_access.bin", "hidden.dat", "reference.txt"):
        assert child.files[name] == parent.files[name]
    assert store.load(parent.snapshot_id) == parent
    assert store.load(child.snapshot_id) == child


def test_executable_vs_nonidentity_permission_changes(store, parent):
    with store.edit(parent, scope) as workspace:
        (workspace.path / "src/operator.py").chmod(0o400)
        unchanged = store.create_candidate(parent, workspace)
    assert unchanged.no_change
    assert unchanged.diff == ()
    assert records(store) == [f"{parent.snapshot_id}.json"]

    with store.edit(parent, scope) as workspace:
        (workspace.path / "src/operator.py").chmod(0o755)
        result = store.create_candidate(parent, workspace)
    assert result.diff == (FileChange("src/operator.py", "modified"),)
    assert result.snapshot.files["src/operator.py"].executable


def test_rename_is_deletion_and_addition(store, parent):
    with store.edit(parent, scope) as workspace:
        (workspace.path / "src/operator.py").rename(workspace.path / "src/renamed.py")
        result = store.create_candidate(parent, workspace)
    assert result.diff == (
        FileChange("src/operator.py", "deleted"),
        FileChange("src/renamed.py", "added"),
    )
    assert "src/operator.py" not in result.snapshot.files


@pytest.mark.parametrize("action", ["modify", "delete", "executable"])
def test_readonly_changes_reject_entire_candidate_even_after_chmod(store, parent, action):
    with store.edit(parent, scope) as workspace:
        workspace.write_bytes("src/legal.py", b"otherwise legal")
        reference = workspace.path / "reference.txt"
        reference.chmod(0o644)
        if action == "modify":
            reference.write_bytes(b"tampered")
        elif action == "delete":
            reference.unlink()
        else:
            reference.chmod(0o755)
        with pytest.raises(ScopeViolation) as error:
            store.create_candidate(parent, workspace)
        assert error.value.paths == ("reference.txt",)
    assert records(store) == [f"{parent.snapshot_id}.json"]
    assert store.load(parent.snapshot_id) == parent


@pytest.mark.parametrize("name", ["no_access.bin", "hidden.dat", "unknown.txt"])
def test_direct_addition_to_no_access_or_hidden_paths_is_rejected(store, parent, name):
    with store.edit(parent, scope) as workspace:
        (workspace.path / name).write_bytes(b"attempted override")
        with pytest.raises(ScopeViolation) as error:
            store.create_candidate(parent, workspace)
        assert error.value.paths == (name,)
    assert len(records(store)) == 1


def test_new_file_must_be_both_managed_and_editable(tmp_path, parent):
    store = SnapshotStore(tmp_path / "restricted", FileRules(lambda path: path in parent.files, "existing files only"))
    with store.edit(parent, scope) as workspace:
        workspace.write_bytes("src/unmanaged.py", b"not managed")
        with pytest.raises(ScopeViolation, match="unmanaged"):
            store.create_candidate(parent, workspace)
    assert not records(store)


def test_candidate_caches_are_filtered_without_deletion(store, parent):
    with store.edit(parent, scope) as workspace:
        workspace.write_bytes("src/operator.py", b"changed")
        workspace.write_bytes("src/cache.pyc", b"compiled")
        workspace.write_bytes("src/__pycache__/anything.txt", b"cache")
        result = store.create_candidate(parent, workspace)
        assert (workspace.path / "src/cache.pyc").exists()
        assert (workspace.path / "src/__pycache__/anything.txt").exists()
    assert result.diff == (FileChange("src/operator.py", "modified"),)
    assert set(result.snapshot.files) == set(parent.files)


@pytest.mark.parametrize("name", ["old.pyc", "__pycache__/old", "generated/old"])
def test_existing_files_cannot_be_hidden_by_exclusion_rules(tmp_path, name):
    store = SnapshotStore(tmp_path / "store", FileRules(all_files, "all", exclude=lambda path: path == "generated"))
    parent = store.save(build_snapshot({name: FileState(b"tracked state")}))
    with pytest.raises(SnapshotError, match="conflict"):
        with store.edit(parent, scope):
            pytest.fail("Conflicting edit directory must not be delivered")
    with pytest.raises(SnapshotError, match="conflict"):
        store.create_candidate(parent, CandidateDirectory(tmp_path, parent.snapshot_id, scope))


def test_gitignore_does_not_change_filtering_and_logs_are_not_implicitly_excluded(store, parent):
    with store.edit(parent, scope) as workspace:
        workspace.write_bytes(".gitignore", b"src/new.log\nlogs/\n")
        workspace.write_bytes("src/new.log", b"managed file")
        result = store.create_candidate(parent, workspace)
    assert {change.path for change in result.diff} == {".gitignore", "src/new.log"}
    assert result.snapshot.files["src/new.log"].content == b"managed file"


@pytest.mark.parametrize("kind", ["file-link", "directory-link", "fifo"])
def test_candidate_scan_refuses_symlinks_and_special_files(store, parent, tmp_path, kind):
    if kind == "fifo" and not hasattr(os, "mkfifo"):
        pytest.skip("FIFO creation is unavailable")
    with store.edit(parent, scope) as workspace:
        path = workspace.path / "src/invalid"
        if kind == "file-link":
            path.symlink_to(workspace.path / "reference.txt")
        elif kind == "directory-link":
            path.symlink_to(tmp_path, target_is_directory=True)
        else:
            os.mkfifo(path)
        with pytest.raises(SnapshotError, match="regular file"):
            store.create_candidate(parent, workspace)
    assert len(records(store)) == 1


@pytest.mark.parametrize("name", ["reference.txt", "no_access.bin", "hidden.dat"])
def test_candidate_capability_checks_permissions_before_writing(store, parent, name):
    with store.edit(parent, scope) as workspace:
        with pytest.raises(ScopeViolation):
            workspace.write_bytes(name, b"not allowed")
        with pytest.raises(ScopeViolation):
            workspace.delete(name)
        with pytest.raises(ValueError):
            workspace.write_bytes("../outside", b"escape")
        assert store.create_candidate(parent, workspace).no_change


def test_materialization_cas_mismatch_is_not_delivered_or_left_behind(store, parent, tmp_path):
    workspaces = tmp_path / "workspaces"
    workspaces.mkdir()
    target_sha = hashlib.sha256(parent.files["src/operator.py"].content).hexdigest()
    cas_obj = store.cas.object_path(target_sha)
    cas_obj.chmod(0o644)
    cas_obj.write_bytes(b"corrupted-short")
    with pytest.raises(SnapshotError, match=r"CAS object|materialize"):
        with store.materialize(parent, workspace_parent=workspaces):
            pytest.fail("Mismatched directory must not be delivered")
    assert not list(workspaces.iterdir())


def test_materialization_collision_never_overwrites_a_file(store, parent, tmp_path, monkeypatch):
    workspaces = tmp_path / "workspaces"
    workspaces.mkdir()
    original = workspace_manager.resolve_safe_path

    def collide(root, relative, *, create_parents=False, error_cls=ValueError):
        target = original(root, relative, create_parents=create_parents, error_cls=error_cls)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"preexisting collision")
        return target

    monkeypatch.setattr(workspace_manager, "resolve_safe_path", collide)
    with pytest.raises(SnapshotError, match=r"CAS object|materialize"):
        with store.materialize(parent, workspace_parent=workspaces):
            pytest.fail("Colliding directory must not be delivered")
    assert not list(workspaces.iterdir())


def test_file_directory_conflict_is_rejected_before_storage(store):
    with pytest.raises(SnapshotError, match="conflict"):
        store.save(build_snapshot({"a": FileState(b"file"), "a/b": FileState(b"nested")}))
    assert not records(store)


def test_text_binary_and_mode_diff_display_are_separate_from_authorization():
    before = {
        "text": FileState(b"old\n"),
        "no_nl": FileState(b"old"),
        "binary": FileState(b"\xff"),
        "nul_bin": FileState(b"\x00old"),
        "mode": FileState(b"same"),
    }
    after = {
        "text": FileState(b"new\n"),
        "no_nl": FileState(b"new"),
        "binary": FileState(b"\x00\xff"),
        "nul_bin": FileState(b"\x00new"),
        "mode": FileState(b"same", True),
    }
    assert all(change.kind == "modified" for change in actual_diff(before, after))
    display = format_diff(before, after)
    assert "-old\n+new\n" in display
    assert "-old\n\\ No newline at end of file\n+new\n" in display
    assert "binary: 1 -> 2 bytes" in display
    assert "binary: 4 -> 4 bytes" in display
    assert "executable: False -> True" in display


def test_only_new_cache_files_and_empty_directories_do_not_create_a_candidate(store, parent):
    with store.edit(parent, scope) as workspace:
        workspace.write_bytes("src/new.pyc", b"compiled")
        (workspace.path / "empty").mkdir()
        result = store.create_candidate(parent, workspace)
    assert result.no_change
    assert len(records(store)) == 1


def test_rename_checks_both_source_and_destination_permissions(store, parent):
    with store.edit(parent, scope) as workspace:
        (workspace.path / "reference.txt").rename(workspace.path / "src/reference.txt")
        with pytest.raises(ScopeViolation) as error:
            store.create_candidate(parent, workspace)
    assert error.value.paths == ("reference.txt",)
    assert len(records(store)) == 1


def test_load_validates_file_content_even_when_json_is_well_formed(store, parent):
    path = store.directory / f"{parent.snapshot_id}.json"
    data = json.loads(path.read_bytes())
    orig_sha = data["files"]["src/operator.py"]["sha256"]
    data["files"]["src/operator.py"]["sha256"] = "f" * 64
    path.write_text(json.dumps(data))
    with pytest.raises(SnapshotError, match="identifier"):
        store.load(parent.snapshot_id)

    # Restore valid manifest and tamper underlying CAS object bytes -> load must reject.
    data["files"]["src/operator.py"]["sha256"] = orig_sha
    path.write_text(json.dumps(data))
    cas_obj = store.cas.object_path(orig_sha)
    cas_obj.chmod(0o644)
    tampered = b"X" * len(parent.files["src/operator.py"].content)
    cas_obj.write_bytes(tampered)
    with pytest.raises(SnapshotError, match="Cannot load snapshot"):
        store.load(parent.snapshot_id)


def test_invalid_successor_relationship_is_rejected(store, parent):
    invalid = replace(parent, parent_id=parent.snapshot_id)
    with pytest.raises(SnapshotError, match="own parent"):
        store.save(invalid)


def test_loaded_snapshot_file_cannot_be_a_symlink(store, parent, tmp_path):
    original = store.directory / f"{parent.snapshot_id}.json"
    outside = tmp_path / "outside.json"
    original.rename(outside)
    original.symlink_to(outside)
    with pytest.raises(SnapshotError, match="symlinks"):
        store.load(parent.snapshot_id)
    with pytest.raises(SnapshotError):
        store.save(parent)
    assert original.is_symlink()


def test_actual_target_filesystem_case_collision_behavior(store, tmp_path):
    probe = tmp_path / "case-probe"
    probe.mkdir()
    (probe / "a").write_bytes(b"probe")
    case_sensitive = not (probe / "A").exists()
    snapshot = build_snapshot({"a": FileState(b"lower"), "A": FileState(b"upper")})
    if case_sensitive:
        with store.materialize(snapshot) as root:
            assert (root / "a").read_bytes() == b"lower"
            assert (root / "A").read_bytes() == b"upper"
    else:
        with pytest.raises(SnapshotError, match=r"CAS object|materialize"):
            with store.materialize(snapshot):
                pytest.fail("Case-colliding directory must not be delivered")
