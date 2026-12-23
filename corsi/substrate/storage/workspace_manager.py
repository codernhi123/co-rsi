# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Managed workspace lifecycle, graded low-copy materialization, and incremental stat scanning."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import stat
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from filelock import FileLock

from corsi.contracts.models import FileAccess, FileChange, FileState, validate_relative_path
from corsi.contracts.storage import WorkspaceLease
from corsi.substrate.storage._archive_storage import durable_publish, encode_json
from corsi.substrate.storage.cas import ContentAddressableStore
from corsi.substrate.storage.hashing import (
    host_boot_id,
    stream_copy_and_hash,
    try_reflink,
)
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.storage.snapshot_manifest import ManifestFileEntry, TreeManifest

SUBSECOND_RACY_NS = 5_000_000  # 5 ms window for high-resolution filesystems
COARSE_RACY_NS = 1_000_000_000  # 1 s window when timestamps are second-aligned
_HARDLINK_FALLBACK_ERRNOS = frozenset(
    {
        errno.EXDEV,
        errno.EPERM,
        errno.EACCES,
        errno.EOPNOTSUPP,
        getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
        errno.ENOSYS,
        errno.EMLINK,
    }
)


@dataclass(frozen=True)
class StatEntry:
    """Cached metadata snapshot captured immediately after workspace materialization."""

    path: str
    sha256: str
    size: int
    mtime_ns: int
    ctime_ns: int
    ino: int
    dev: int
    executable: bool
    access: FileAccess
    materialized_at_ns: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "sha256": self.sha256,
            "size": self.size,
            "mtime_ns": self.mtime_ns,
            "ctime_ns": self.ctime_ns,
            "ino": self.ino,
            "dev": self.dev,
            "executable": self.executable,
            "access": self.access.value,
            "materialized_at_ns": self.materialized_at_ns,
        }

    @classmethod
    def from_dict(cls, mapping: dict[str, Any]) -> StatEntry:
        return cls(
            path=mapping["path"],
            sha256=mapping["sha256"],
            size=int(mapping["size"]),
            mtime_ns=int(mapping["mtime_ns"]),
            ctime_ns=int(mapping["ctime_ns"]),
            ino=int(mapping["ino"]),
            dev=int(mapping["dev"]),
            executable=bool(mapping["executable"]),
            access=FileAccess(mapping["access"]),
            materialized_at_ns=int(mapping["materialized_at_ns"]),
        )


@dataclass(frozen=True)
class StatIndex:
    """External stat index persisted outside the workspace directory."""

    lease_id: str
    saved_at_ns: int
    entries: Mapping[str, StatEntry]

    def __post_init__(self) -> None:
        object.__setattr__(self, "entries", MappingProxyType(dict(self.entries)))

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": 1,
            "lease_id": self.lease_id,
            "saved_at_ns": self.saved_at_ns,
            "entries": {k: v.to_dict() for k, v in sorted(self.entries.items())},
        }
        durable_publish(path, encode_json(payload), replace=True)

    @classmethod
    def load(cls, path: Path) -> StatIndex | None:
        if not path.is_file():
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("schema_version") != 1 or not isinstance(payload.get("entries"), dict):
            raise ValueError(f"Invalid StatIndex format: {path}")
        entries = {k: StatEntry.from_dict(v) for k, v in payload["entries"].items()}
        return cls(
            lease_id=str(payload["lease_id"]),
            saved_at_ns=int(payload["saved_at_ns"]),
            entries=entries,
        )


@dataclass(frozen=True)
class ManagedWorkspace:
    """An active leased workspace ready for operator/worker execution."""

    lease: WorkspaceLease
    path: Path
    parent_id: str
    scope: ScopeGuard
    stat_index_path: Path


def check_regular_dir(path: Path, *, error_cls: type[Exception] = ValueError) -> None:
    if not stat.S_ISDIR(path.lstat().st_mode):
        raise error_cls(f"Expected a directory without symlinks: {path}")


def resolve_safe_path(
    root: Path,
    relative: str,
    *,
    create_parents: bool = False,
    error_cls: type[Exception] = ValueError,
) -> Path:
    validate_relative_path(relative)
    check_regular_dir(root, error_cls=error_cls)
    current = root
    for part in relative.split("/")[:-1]:
        current /= part
        if create_parents:
            try:
                current.mkdir()
            except FileExistsError:
                pass
        check_regular_dir(current, error_cls=error_cls)
    return root / relative


def read_regular_file(root: Path, relative: str, *, error_cls: type[Exception] = ValueError) -> FileState:
    path = resolve_safe_path(root, relative, error_cls=error_cls)
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise error_cls(f"Expected a regular file without symlinks: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags, mode=0o600), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
            raise error_cls(f"File changed during capture: {path}")
        return FileState(stream.read(), bool(opened.st_mode & 0o111))


def scan_full_directory(
    root: Path,
    rules: Any | None = None,
    *,
    error_cls: type[Exception] = ValueError,
) -> dict[str, FileState]:
    """Read all regular managed files under `root` without following symlinks."""
    check_regular_dir(root, error_cls=error_cls)
    files: dict[str, FileState] = {}

    def visit(directory: Path) -> None:
        with os.scandir(directory) as entries:
            for entry in entries:
                path = Path(entry.path)
                relative = path.relative_to(root).as_posix()
                is_directory = entry.is_dir(follow_symlinks=False)
                if rules is not None and rules.excludes(relative, directory=is_directory):
                    continue
                if is_directory:
                    check_regular_dir(path, error_cls=error_cls)
                    visit(path)
                else:
                    files[relative] = read_regular_file(root, relative, error_cls=error_cls)

    visit(root)
    return files


def force_rmtree(tree: Path) -> None:
    """Remove a directory tree containing read-only (0o444/0o555) files or dirs."""
    if not tree.exists() and not tree.is_symlink():
        return
    if tree.is_symlink():
        tree.unlink()
        return
    if os.name == "posix":
        os.chmod(tree, stat.S_IRWXU)
        for root_str, dirnames, _ in os.walk(tree, topdown=True, followlinks=False):
            root_path = Path(root_str)
            for dname in dirnames:
                dpath = root_path / dname
                if not dpath.is_symlink():
                    os.chmod(dpath, stat.S_IRWXU)
        shutil.rmtree(tree)
    else:
        def _clear_readonly(func, path, _exc):
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
            func(path)

        shutil.rmtree(tree, onexc=_clear_readonly)


def _link_or_copy_readonly_nonexec(cas_obj: Path, dest: Path, expected_sha: str) -> None:
    if try_reflink(cas_obj, dest):
        dest.chmod(0o444)
        return
    try:
        os.link(cas_obj, dest)
        return
    except OSError as exc:
        if exc.errno not in _HARDLINK_FALLBACK_ERRNOS:
            raise
    copied_sha, _ = stream_copy_and_hash(cas_obj, dest, fsync=False)
    if copied_sha != expected_sha:
        raise ValueError(f"CAS object corrupted while materializing: {cas_obj}")
    dest.chmod(0o444)


def _reflink_or_copy(cas_obj: Path, dest: Path, expected_sha: str, mode: int) -> None:
    if not try_reflink(cas_obj, dest):
        copied_sha, _ = stream_copy_and_hash(cas_obj, dest, fsync=False)
        if copied_sha != expected_sha:
            raise ValueError(f"CAS object corrupted while materializing: {cas_obj}")
    dest.chmod(mode)


def materialize_tree(
    entries: Mapping[str, ManifestFileEntry],
    cas: ContentAddressableStore,
    dest_dir: Path,
    *,
    readonly_paths: set[str] | frozenset[str] = frozenset(),
    access_map: Mapping[str, FileAccess] | None = None,
    allow_readonly_hardlink: bool = False,
    verify_cas: bool = False,
    error_cls: type[Exception] = ValueError,
) -> dict[str, StatEntry]:
    """Materialize CAS-backed entries into `dest_dir` with graded low-copy semantics."""
    check_regular_dir(dest_dir, error_cls=error_cls)
    stat_entries: dict[str, StatEntry] = {}
    try:
        for rel, entry in entries.items():
            dest = resolve_safe_path(dest_dir, rel, create_parents=True, error_cls=error_cls)
            cas_obj = cas.object_path(entry.sha256)
            cas_info = cas_obj.lstat()
            if not stat.S_ISREG(cas_info.st_mode) or cas_info.st_size != entry.size:
                raise error_cls(f"CAS object missing or size mismatch for {rel}: {entry.sha256}")
            if verify_cas:
                cas.verify_object(entry.sha256, expected_size=entry.size)

            is_ro = rel in readonly_paths
            if is_ro and not entry.executable:
                if allow_readonly_hardlink:
                    _link_or_copy_readonly_nonexec(cas_obj, dest, entry.sha256)
                else:
                    _reflink_or_copy(cas_obj, dest, entry.sha256, 0o444)
            elif is_ro and entry.executable:
                _reflink_or_copy(cas_obj, dest, entry.sha256, 0o555)
            else:
                mode = 0o755 if entry.executable else 0o644
                _reflink_or_copy(cas_obj, dest, entry.sha256, mode)

            info = dest.lstat()
            recorded_at_ns = time.time_ns()
            access = (
                access_map[rel]
                if access_map is not None and rel in access_map
                else (FileAccess.READONLY if is_ro else FileAccess.EDITABLE)
            )
            stat_entries[rel] = StatEntry(
                path=rel,
                sha256=entry.sha256,
                size=entry.size,
                mtime_ns=info.st_mtime_ns,
                ctime_ns=info.st_ctime_ns,
                ino=info.st_ino,
                dev=info.st_dev,
                executable=entry.executable,
                access=access,
                materialized_at_ns=recorded_at_ns,
            )
    except (OSError, ValueError) as exc:
        raise error_cls(f"Cannot materialize snapshot in {dest_dir}: {exc}") from exc
    return stat_entries


def _is_racy_clean(entry: StatEntry, saved_at_ns: int) -> bool:
    coarse = (entry.mtime_ns % 1_000_000 == 0) and (entry.ctime_ns % 1_000_000 == 0)
    window = COARSE_RACY_NS if coarse else SUBSECOND_RACY_NS
    return entry.mtime_ns >= (saved_at_ns - window)


def _stat_matches(entry: StatEntry, info: os.stat_result) -> bool:
    executable = bool(info.st_mode & 0o111)
    return (
        info.st_size == entry.size
        and info.st_mtime_ns == entry.mtime_ns
        and info.st_ctime_ns == entry.ctime_ns
        and info.st_ino == entry.ino
        and info.st_dev == entry.dev
        and executable == entry.executable
    )


def _can_reuse_cached_stat(
    cached: StatEntry | None,
    info: os.stat_result,
    saved_at_ns: int,
) -> bool:
    if cached is None:
        return False
    return _stat_matches(cached, info) and not _is_racy_clean(cached, saved_at_ns)


def scan_incremental(
    workspace_path: Path,
    parent_visible_entries: Mapping[str, ManifestFileEntry],
    rules: Any | None,
    stat_index: StatIndex | None,
    *,
    error_cls: type[Exception] = ValueError,
) -> tuple[dict[str, ManifestFileEntry], dict[str, bytes], tuple[FileChange, ...]]:
    """Incrementally scan a workspace using `stat_index`, returning new entries, dirty bytes, and diff."""
    if stat_index is None:
        scanned = scan_full_directory(workspace_path, rules, error_cls=error_cls)
        entries: dict[str, ManifestFileEntry] = {}
        dirty_bytes: dict[str, bytes] = {}
        for path, state in scanned.items():
            digest = hashlib.sha256(state.content).hexdigest()
            entry = ManifestFileEntry(digest, len(state.content), state.executable)
            entries[path] = entry
            if path not in parent_visible_entries or parent_visible_entries[path] != entry:
                dirty_bytes[path] = state.content
        changes = _diff_entries(parent_visible_entries, entries)
        return entries, dirty_bytes, changes

    check_regular_dir(workspace_path, error_cls=error_cls)
    after_entries: dict[str, ManifestFileEntry] = {}
    dirty_bytes = {}

    def visit(directory: Path) -> None:
        with os.scandir(directory) as dir_entries:
            for item in dir_entries:
                path = Path(item.path)
                relative = path.relative_to(workspace_path).as_posix()
                is_directory = item.is_dir(follow_symlinks=False)
                if rules is not None and rules.excludes(relative, directory=is_directory):
                    continue
                if is_directory:
                    check_regular_dir(path, error_cls=error_cls)
                    visit(path)
                    continue
                validate_relative_path(relative)
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode):
                    raise error_cls(f"Expected a regular file without symlinks: {path}")
                cached = stat_index.entries.get(relative)
                if relative in parent_visible_entries and _can_reuse_cached_stat(cached, info, stat_index.saved_at_ns):
                    after_entries[relative] = parent_visible_entries[relative]
                    continue

                state = read_regular_file(workspace_path, relative, error_cls=error_cls)
                digest = hashlib.sha256(state.content).hexdigest()
                entry = ManifestFileEntry(digest, len(state.content), state.executable)
                after_entries[relative] = entry
                if relative not in parent_visible_entries or parent_visible_entries[relative] != entry:
                    dirty_bytes[relative] = state.content

    visit(workspace_path)
    changes = _diff_entries(parent_visible_entries, after_entries)
    return after_entries, dirty_bytes, changes


def _diff_entries(
    before: Mapping[str, ManifestFileEntry],
    after: Mapping[str, ManifestFileEntry],
) -> tuple[FileChange, ...]:
    changes: list[FileChange] = []
    for path in sorted(before.keys() | after.keys()):
        if path not in before:
            changes.append(FileChange(path, "added"))
        elif path not in after:
            changes.append(FileChange(path, "deleted"))
        elif before[path] != after[path]:
            changes.append(FileChange(path, "modified"))
    return tuple(changes)


def _pid_alive(pid: int, recorded_boot_id: str | None) -> bool:
    current_boot = host_boot_id()
    if recorded_boot_id is not None and current_boot is not None and recorded_boot_id != current_boot:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


ArchiveCallback = Callable[[Path, WorkspaceLease], object]


class WorkspaceManager:
    """Authoritative lease registry, low-copy workspace provisioner, and orphan reconciler."""

    def __init__(self, run_root: str | Path) -> None:
        self.run_root = Path(run_root)
        self.store_dir = self.run_root / ".corsi-store"
        self.leases_path = self.store_dir / "leases.json"
        self.indexes_dir = self.store_dir / "indexes"

    def _lock(self) -> FileLock:
        self.store_dir.mkdir(parents=True, exist_ok=True)
        return FileLock(str(self.leases_path) + ".lock")

    def _load_leases_unlocked(self) -> dict[str, WorkspaceLease]:
        if not self.leases_path.is_file():
            return {}
        payload = json.loads(self.leases_path.read_text(encoding="utf-8"))
        if payload.get("schema_version") != 1 or not isinstance(payload.get("leases"), dict):
            raise ValueError(f"Invalid workspace lease registry: {self.leases_path}")
        return {lid: WorkspaceLease.from_dict(row) for lid, row in payload["leases"].items()}

    def _save_leases_unlocked(self, leases: Mapping[str, WorkspaceLease]) -> None:
        self.store_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": 1,
            "leases": {lid: leases[lid].to_dict() for lid in sorted(leases)},
        }
        durable_publish(self.leases_path, encode_json(payload), replace=True)

    def get_lease(self, lease_id: str) -> WorkspaceLease | None:
        with self._lock():
            return self._load_leases_unlocked().get(lease_id)

    def list_leases(self) -> tuple[WorkspaceLease, ...]:
        with self._lock():
            leases = self._load_leases_unlocked()
        return tuple(leases[k] for k in sorted(leases))

    def active_parent_ids(self) -> set[str]:
        return {
            lease.parent_id for lease in self.list_leases() if lease.state in ("provisioning", "active", "releasing")
        }

    def stat_index_path(self, lease_id: str) -> Path:
        return self.indexes_dir / f"{lease_id}.stat.json"

    def load_stat_index(self, lease_id: str) -> StatIndex | None:
        return StatIndex.load(self.stat_index_path(lease_id))

    def _update_lease_state(self, lease_id: str, state: str) -> WorkspaceLease:
        with self._lock():
            leases = self._load_leases_unlocked()
            existing = leases.get(lease_id)
            if existing is None:
                raise KeyError(f"Unknown workspace lease: {lease_id}")
            updated = WorkspaceLease(
                lease_id=existing.lease_id,
                execution_id=existing.execution_id,
                parent_id=existing.parent_id,
                path=existing.path,
                owner_pid=existing.owner_pid,
                host_boot_id=existing.host_boot_id,
                created_at=existing.created_at,
                state=state,  # type: ignore[arg-type]
                artifact_globs=existing.artifact_globs,
            )
            leases[lease_id] = updated
            self._save_leases_unlocked(leases)
            return updated

    def provision(
        self,
        parent_manifest: TreeManifest,
        cas: ContentAddressableStore,
        scope: ScopeGuard,
        *,
        workspace_parent: Path | None = None,
        lease_id: str | None = None,
        execution_id: str | None = None,
        artifact_globs: Iterable[str] = (),
        allow_readonly_hardlink: bool = False,
        error_cls: type[Exception] = ValueError,
    ) -> ManagedWorkspace:
        """Create an isolated leased workspace via graded low-copy and external StatIndex."""
        parent_dir = Path(workspace_parent) if workspace_parent is not None else (self.run_root / "workspaces")
        parent_dir.mkdir(parents=True, exist_ok=True)
        resolved_lease_id = lease_id or (
            hashlib.sha256(execution_id.encode()).hexdigest() if execution_id else f"ws-{uuid.uuid4().hex}"
        )
        ws_dir = parent_dir / resolved_lease_id
        if ws_dir.exists() or ws_dir.is_symlink():
            raise error_cls(f"Workspace directory already exists: {ws_dir}")

        lease = WorkspaceLease(
            lease_id=resolved_lease_id,
            execution_id=execution_id,
            parent_id=parent_manifest.snapshot_id,
            path=str(ws_dir),
            owner_pid=os.getpid(),
            host_boot_id=host_boot_id(),
            created_at=time.time(),
            state="provisioning",
            artifact_globs=tuple(artifact_globs),
        )
        with self._lock():
            leases = self._load_leases_unlocked()
            leases[resolved_lease_id] = lease
            self._save_leases_unlocked(leases)

        visible_names = set(scope.visible_paths(parent_manifest.files, warn=True))
        visible_entries = {path: parent_manifest.files[path] for path in visible_names}
        access_map = {path: scope.resolve(path) for path in visible_names}
        readonly_paths = {path for path, access in access_map.items() if access == FileAccess.READONLY}

        stat_path = self.stat_index_path(resolved_lease_id)
        try:
            ws_dir.mkdir(parents=True, exist_ok=False)
            stat_entries = materialize_tree(
                visible_entries,
                cas,
                ws_dir,
                readonly_paths=readonly_paths,
                access_map=access_map,
                allow_readonly_hardlink=allow_readonly_hardlink,
                error_cls=error_cls,
            )
            saved_at_ns = time.time_ns()
            StatIndex(resolved_lease_id, saved_at_ns, stat_entries).save(stat_path)
            active_lease = self._update_lease_state(resolved_lease_id, "active")
            return ManagedWorkspace(
                lease=active_lease,
                path=ws_dir,
                parent_id=parent_manifest.snapshot_id,
                scope=scope,
                stat_index_path=stat_path,
            )
        except BaseException:
            if ws_dir.exists() or ws_dir.is_symlink():
                force_rmtree(ws_dir)
            stat_path.unlink(missing_ok=True)
            self._update_lease_state(resolved_lease_id, "abandoned")
            raise

    def release(
        self,
        lease_id: str,
        *,
        archive_callback: ArchiveCallback | None = None,
    ) -> WorkspaceLease:
        """Archive workspace artifacts before deletion, keeping directory intact if archiving fails."""
        lease = self.get_lease(lease_id)
        if lease is None:
            raise KeyError(f"Unknown workspace lease: {lease_id}")
        if lease.state == "released":
            return lease
        releasing = self._update_lease_state(lease_id, "releasing")
        ws_dir = Path(releasing.path)
        if archive_callback is not None and ws_dir.exists():
            archive_callback(ws_dir, releasing)
        if ws_dir.exists() or ws_dir.is_symlink():
            force_rmtree(ws_dir)
        self.stat_index_path(lease_id).unlink(missing_ok=True)
        return self._update_lease_state(lease_id, "released")

    def reconcile_orphans(
        self,
        workspaces_root: Path | None = None,
        *,
        active_execution_ids: Iterable[str] = (),
        archive_callback: ArchiveCallback | None = None,
    ) -> dict[str, list[str]]:
        """Reconcile leases and physical workspace directories after process recovery."""
        ws_root = Path(workspaces_root) if workspaces_root is not None else (self.run_root / "workspaces")
        active_execs = set(active_execution_ids)
        report: dict[str, list[str]] = {
            "archived_and_removed": [],
            "removed_unregistered": [],
            "kept_active": [],
            "cleaned_stale_records": [],
        }

        with self._lock():
            leases = self._load_leases_unlocked()

        registered_paths: dict[Path, WorkspaceLease] = {}
        for lease in leases.values():
            registered_paths[Path(lease.path).resolve()] = lease

        # 1. Inspect leased workspaces.
        updated_leases = dict(leases)
        for lease_id, lease in leases.items():
            if lease.state in ("released", "abandoned"):
                continue
            ws_path = Path(lease.path)
            still_alive = (lease.execution_id is not None and lease.execution_id in active_execs) or (
                lease.execution_id is None
                and lease.state == "active"
                and _pid_alive(lease.owner_pid, lease.host_boot_id)
            )
            if still_alive and ws_path.exists():
                report["kept_active"].append(lease_id)
                continue

            if ws_path.exists() or ws_path.is_symlink():
                if archive_callback is not None and ws_path.exists():
                    archive_callback(ws_path, lease)
                force_rmtree(ws_path)
                self.stat_index_path(lease_id).unlink(missing_ok=True)
                target_state = "released" if lease.state == "releasing" else "abandoned"
                report["archived_and_removed"].append(lease_id)
            else:
                self.stat_index_path(lease_id).unlink(missing_ok=True)
                target_state = "released" if lease.state == "releasing" else "abandoned"
                report["cleaned_stale_records"].append(lease_id)

            updated_leases[lease_id] = WorkspaceLease(
                lease_id=lease.lease_id,
                execution_id=lease.execution_id,
                parent_id=lease.parent_id,
                path=lease.path,
                owner_pid=lease.owner_pid,
                host_boot_id=lease.host_boot_id,
                created_at=lease.created_at,
                state=target_state,  # type: ignore[arg-type]
                artifact_globs=lease.artifact_globs,
            )

        with self._lock():
            current = self._load_leases_unlocked()
            current.update(updated_leases)
            self._save_leases_unlocked(current)

        # 2. Inspect unregistered physical directories under workspaces_root.
        if ws_root.is_dir():
            for child in sorted(ws_root.iterdir()):
                if child.name.startswith("."):
                    continue
                resolved_child = child.resolve()
                if resolved_child in registered_paths:
                    continue
                if child.is_dir() or child.is_symlink():
                    if archive_callback is not None and child.is_dir():
                        synthetic = WorkspaceLease(
                            lease_id=child.name,
                            execution_id=None,
                            parent_id="unknown",
                            path=str(child),
                            owner_pid=os.getpid(),
                            host_boot_id=host_boot_id(),
                            created_at=time.time(),
                            state="abandoned",
                        )
                        archive_callback(child, synthetic)
                    force_rmtree(child)
                    report["removed_unregistered"].append(child.name)

        return report
