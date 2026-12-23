# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Content-addressed V1 snapshots, lightweight TreeManifests, and candidate assembly (S_02)."""

from __future__ import annotations

import difflib
import hashlib
import os
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType

from corsi.contracts.models import (
    FileAccess,
    FileChange,
    FileState,
    ScopeView,
    Snapshot,
    validate_relative_path,
)
from corsi.substrate.storage.cas import ContentAddressableStore
from corsi.substrate.storage.pin_store import PinRegistry
from corsi.substrate.storage.scope_guard import ScopeGuard, ScopeViolationDetail
from corsi.substrate.storage.snapshot_manifest import (
    ManifestFileEntry,
    TreeManifest,
    build_manifest,
    compute_snapshot_id,
    load_manifest,
    save_manifest,
    validate_manifest,
)
from corsi.substrate.storage.workspace_manager import (
    ManagedWorkspace,
    WorkspaceManager,
    check_regular_dir,
    materialize_tree,
    read_regular_file,
    resolve_safe_path,
    scan_full_directory,
    scan_incremental,
)


class SnapshotError(RuntimeError):
    """A snapshot operation failed without delivering a usable result."""


class ScopeViolation(SnapshotError):
    def __init__(
        self,
        paths: Iterable[str],
        *,
        violations: tuple[ScopeViolationDetail, ...] = (),
        unmanaged_paths: tuple[str, ...] = (),
    ) -> None:
        self.paths = tuple(sorted(set(paths)))
        self.violations = violations
        self.unmanaged_paths = unmanaged_paths
        reasons = []
        for item in violations:
            matches = ", ".join(f"{rule.access}: {rule.pattern}" for rule in item.matched_rules)
            reasons.append(f"{item.path} ({item.kind}, {item.access}; {matches or 'unauthorized: no matching rule'})")
        reasons.extend(f"{path} (outside managed scope)" for path in unmanaged_paths)
        detail = "; ".join(reasons) if reasons else ", ".join(self.paths)
        super().__init__(f"Candidate contains unauthorized changes: {detail}")


@dataclass(frozen=True)
class FileRules:
    """Run-fixed file selection policy; callbacks are trusted substrate code.

    `managed` decides whether a newly created file belongs to the target.
    `exclude` supplements mandatory Python cache filtering and is also applied
    to ancestor directory paths. `description` identifies the selection in errors.
    """

    managed: Callable[[str], bool]
    description: str
    exclude: Callable[[str], bool] | None = None

    def excludes(self, path: str, *, directory: bool = False) -> bool:
        parts = path.split("/")
        directories = parts if directory else parts[:-1]
        if "__pycache__" in directories or (not directory and path.endswith(".pyc")):
            return True
        return self.exclude is not None and any(
            self.exclude("/".join(parts[:index])) for index in range(1, len(parts) + 1)
        )


@dataclass(frozen=True)
class CandidateResult:
    """A saved candidate or an explicit no-change result, never a promotion."""

    snapshot: Snapshot | None
    diff: tuple[FileChange, ...]

    @property
    def no_change(self) -> bool:
        return self.snapshot is None


def _manifest_entries(files: Mapping[str, FileState]) -> dict[str, ManifestFileEntry]:
    return {
        path: ManifestFileEntry(
            sha256=hashlib.sha256(state.content).hexdigest(),
            size=len(state.content),
            executable=state.executable,
        )
        for path, state in files.items()
    }


def _snapshot_to_manifest(snapshot: Snapshot) -> TreeManifest:
    return TreeManifest(
        snapshot_id=snapshot.snapshot_id,
        parent_id=snapshot.parent_id,
        root_id=snapshot.root_id,
        files=_manifest_entries(snapshot.files),
    )


def _validate_snapshot(snapshot: Snapshot) -> None:
    manifest = _snapshot_to_manifest(snapshot)
    validate_manifest(manifest, error_cls=SnapshotError)
    if compute_snapshot_id(manifest.files, snapshot.parent_id, snapshot.root_id) != snapshot.snapshot_id:
        raise SnapshotError("Snapshot content or ancestry does not match its identifier")


def build_snapshot(files: Mapping[str, FileState], *, parent: Snapshot | None = None) -> Snapshot:
    """Construct a root or successor snapshot with V1 canonical TreeManifest identity."""
    files = dict(files)
    parent_manifest: TreeManifest | None = None
    if parent is not None:
        _validate_snapshot(parent)
        parent_manifest = _snapshot_to_manifest(parent)
    manifest = build_manifest(_manifest_entries(files), parent=parent_manifest, error_cls=SnapshotError)
    snapshot = Snapshot(manifest.snapshot_id, manifest.parent_id, manifest.root_id, files)
    _validate_snapshot(snapshot)
    return snapshot


def actual_diff(before: Mapping[str, FileState], after: Mapping[str, FileState]) -> tuple[FileChange, ...]:
    changes = []
    for path in sorted(before.keys() | after.keys()):
        if path not in before:
            changes.append(FileChange(path, "added"))
        elif path not in after:
            changes.append(FileChange(path, "deleted"))
        elif before[path] != after[path]:
            changes.append(FileChange(path, "modified"))
    return tuple(changes)


def format_diff(before: Mapping[str, FileState], after: Mapping[str, FileState]) -> str:
    """Human-readable display only; authorization always uses actual_diff."""
    sections = []
    for change in actual_diff(before, after):
        old, new = before.get(change.path), after.get(change.path)
        old_bytes, new_bytes = old.content if old else b"", new.content if new else b""
        sections.append(f"{change.kind}: {change.path}\n")
        if old is not None and new is not None and old.executable != new.executable:
            sections.append(f"executable: {old.executable} -> {new.executable}\n")
        try:
            old_text, new_text = old_bytes.decode("utf-8"), new_bytes.decode("utf-8")
        except UnicodeDecodeError:
            sections.append(f"binary: {len(old_bytes)} -> {len(new_bytes)} bytes\n")
            continue
        if "\x00" in old_text or "\x00" in new_text:
            sections.append(f"binary: {len(old_bytes)} -> {len(new_bytes)} bytes\n")
            continue
        for line in difflib.unified_diff(
            old_text.splitlines(keepends=True),
            new_text.splitlines(keepends=True),
            fromfile=f"a/{change.path}" if old else "/dev/null",
            tofile=f"b/{change.path}" if new else "/dev/null",
        ):
            sections.append(line)
            if not line.endswith("\n"):
                sections.append("\n\\ No newline at end of file\n")
    return "".join(sections)


def _visible(snapshot: Snapshot, scope: ScopeGuard, *, warn: bool = True) -> dict[str, FileState]:
    return {path: snapshot.files[path] for path in scope.visible_paths(snapshot.files, warn=warn)}


@dataclass(frozen=True)
class CandidateDirectory:
    """CandidateWorkspace capability backed by an independently materialized tree."""

    path: Path
    parent_id: str
    scope: ScopeGuard
    max_operations: int | None = None
    resource_validator: Callable[[bytes], object] | None = None
    lease_id: str | None = None
    stat_index_path: Path | None = None
    _operations: int = field(default=0, init=False)

    def _reserve(self) -> None:
        if self.max_operations is not None:
            operations = self._operations + 1
            if operations > self.max_operations:
                raise ValueError("Component patch exceeds edit budget")
            object.__setattr__(self, "_operations", operations)

    def list_paths(self) -> tuple[str, ...]:
        return tuple(
            sorted(
                path
                for path in scan_full_directory(self.path, error_cls=SnapshotError)
                if self.scope.resolve(path) in (FileAccess.EDITABLE, FileAccess.READONLY)
            )
        )

    def access(self, path: str) -> str:
        validate_relative_path(path)
        return self.scope.resolve(path).value

    def read_bytes(self, path: str) -> bytes:
        validate_relative_path(path)
        if self.scope.resolve(path) not in (FileAccess.EDITABLE, FileAccess.READONLY):
            raise ScopeViolation((path,))
        return read_regular_file(self.path, path, error_cls=SnapshotError).content

    def write_bytes(self, path: str, content: bytes) -> None:
        validate_relative_path(path)
        kind = "modified" if (self.path / path).exists() else "added"
        self._check_change(FileChange(path, kind))
        if not isinstance(content, bytes):
            raise TypeError("Candidate file contents must be bytes")
        self._reserve()
        if path == "agent.yaml" and self.resource_validator is not None:
            self.resource_validator(content)
        destination = resolve_safe_path(self.path, path, create_parents=True, error_cls=SnapshotError)
        if destination.exists() or destination.is_symlink():
            read_regular_file(self.path, path, error_cls=SnapshotError)
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(destination, flags, 0o644), "wb") as stream:
            stream.write(content)

    def delete(self, path: str) -> None:
        validate_relative_path(path)
        self._check_change(FileChange(path, "deleted"))
        self._reserve()
        if path == "agent.yaml" and self.resource_validator is not None:
            raise ValueError("Agent resource configuration cannot be deleted")
        read_regular_file(self.path, path, error_cls=SnapshotError)
        (self.path / path).unlink()

    def _check_change(self, change: FileChange) -> None:
        violations = self.scope.violations((change,))
        if violations:
            raise ScopeViolation((change.path,), violations=violations)


class SnapshotStore:
    """V1 content-addressed SnapshotStore backed by read-only CAS and TreeManifests."""

    def __init__(
        self,
        directory: Path,
        rules: FileRules,
        *,
        create: bool = True,
        run_id: str | None = None,
    ) -> None:
        self.run_root = Path(directory)
        self.directory = self.run_root / "snapshots"
        if create:
            self.directory.mkdir(parents=True, exist_ok=True)
        check_regular_dir(self.directory, error_cls=SnapshotError)
        self._rules = rules
        self.cas = ContentAddressableStore(self.run_root)
        self.workspaces = WorkspaceManager(self.run_root)
        self.pins = PinRegistry(self.run_root / ".corsi-store" / "pins.json", run_id=run_id)

    def _ensure_cas_for_snapshot(self, snapshot: Snapshot) -> TreeManifest:
        manifest = _snapshot_to_manifest(snapshot)
        for path, entry in manifest.files.items():
            if not self.cas.exists(entry.sha256):
                self.cas.put_bytes(snapshot.files[path].content)
        return manifest

    def save(self, snapshot: Snapshot) -> Snapshot:
        _validate_snapshot(snapshot)
        try:
            manifest = _snapshot_to_manifest(snapshot)
            for state in snapshot.files.values():
                self.cas.put_bytes(state.content)
            save_manifest(self.directory, manifest, error_cls=SnapshotError)
            return snapshot
        except (OSError, ValueError) as exc:
            raise SnapshotError(f"Cannot save snapshot {snapshot.snapshot_id}: {exc}") from exc

    def load_manifest(self, snapshot_id: str) -> TreeManifest:
        return load_manifest(self.directory, snapshot_id, error_cls=SnapshotError)

    def load(self, snapshot_id: str) -> Snapshot:
        manifest = self.load_manifest(snapshot_id)
        try:
            files = {
                path: FileState(
                    self.cas.read_bytes(entry.sha256, expected_size=entry.size, verify=True),
                    entry.executable,
                )
                for path, entry in manifest.files.items()
            }
        except (OSError, ValueError) as exc:
            raise SnapshotError(f"Cannot load snapshot {snapshot_id}: {exc}") from exc
        return Snapshot(manifest.snapshot_id, manifest.parent_id, manifest.root_id, files)

    def referenced_object_paths(self, snapshot_ids: Iterable[str]) -> set[str]:
        """Return relative `.corsi-store/objects/...` paths referenced by `snapshot_ids`."""
        paths: set[str] = set()
        for sid in snapshot_ids:
            manifest = self.load_manifest(sid)
            for entry in manifest.files.values():
                paths.add(self.cas.relative_object_path(entry.sha256))
        return paths

    @contextmanager
    def materialize_selected(
        self,
        snapshot_id: str,
        select: Callable[[str], bool],
        *,
        workspace_parent: Path | None = None,
    ) -> Iterator[Path]:
        """Validate lightweight TreeManifest identity and materialize selected CAS objects only."""
        manifest = self.load_manifest(snapshot_id)
        selected = {path: entry for path, entry in manifest.files.items() if select(path)}
        with TemporaryDirectory(prefix="corsi-", dir=workspace_parent) as directory:
            root = Path(directory)
            materialize_tree(
                selected,
                self.cas,
                root,
                readonly_paths=frozenset(),
                verify_cas=True,
                error_cls=SnapshotError,
            )
            yield root

    def capture(self, source: Path, paths: Iterable[str]) -> Snapshot:
        """Capture explicit selected files; declaration expansion belongs to the caller."""
        source = Path(source)
        files: dict[str, FileState] = {}
        try:
            check_regular_dir(source, error_cls=SnapshotError)
            for path in paths:
                validate_relative_path(path)
                if self._rules.excludes(path) or not self._rules.managed(path):
                    continue
                files[path] = read_regular_file(source, path, error_cls=SnapshotError)
        except (OSError, ValueError) as exc:
            raise SnapshotError(f"Cannot capture {source}: {exc}") from exc
        if not files:
            raise SnapshotError(f"No managed files in {source}; rules: {self._rules.description}")
        return self.save(build_snapshot(files))

    def _check_exclusions(self, files: Mapping[str, object]) -> None:
        conflicts = [path for path in files if self._rules.excludes(path)]
        if conflicts:
            raise SnapshotError(f"Exclusion rules conflict with existing snapshot files: {conflicts}")

    @staticmethod
    def view(snapshot: Snapshot, scope: ScopeGuard) -> ScopeView:
        _validate_snapshot(snapshot)
        return ScopeView(
            snapshot.snapshot_id,
            {path: state.content for path, state in _visible(snapshot, scope).items()},
        )

    @contextmanager
    def materialize(self, snapshot: Snapshot, *, workspace_parent: Path | None = None) -> Iterator[Path]:
        """Own a complete temporary runtime directory for the duration of the context."""
        _validate_snapshot(snapshot)
        manifest = self._ensure_cas_for_snapshot(snapshot)
        with TemporaryDirectory(prefix="corsi-", dir=workspace_parent) as directory:
            root = Path(directory)
            materialize_tree(
                manifest.files,
                self.cas,
                root,
                readonly_paths=frozenset(),
                error_cls=SnapshotError,
            )
            yield root

    def provision_workspace(
        self,
        parent: Snapshot | TreeManifest,
        scope: ScopeGuard,
        *,
        workspace_parent: Path | None = None,
        lease_id: str | None = None,
        execution_id: str | None = None,
        artifact_globs: Iterable[str] = (),
        allow_readonly_hardlink: bool = False,
    ) -> ManagedWorkspace:
        """Provision a leased workspace via graded low-copy and external StatIndex."""
        if isinstance(parent, Snapshot):
            _validate_snapshot(parent)
            self._check_exclusions(parent.files)
            parent_manifest = self._ensure_cas_for_snapshot(parent)
        else:
            validate_manifest(parent, error_cls=SnapshotError)
            self._check_exclusions(parent.files)
            parent_manifest = parent
        return self.workspaces.provision(
            parent_manifest,
            self.cas,
            scope,
            workspace_parent=workspace_parent,
            lease_id=lease_id,
            execution_id=execution_id,
            artifact_globs=artifact_globs,
            allow_readonly_hardlink=allow_readonly_hardlink,
            error_cls=SnapshotError,
        )

    def release_workspace(self, lease_id: str, *, archive_callback=None):
        """Release a leased workspace after running any pre-release archive hook."""
        return self.workspaces.release(lease_id, archive_callback=archive_callback)

    def reconcile_orphans(
        self,
        *,
        workspace_parent: Path | None = None,
        active_execution_ids: Iterable[str] = (),
        archive_callback=None,
    ) -> dict[str, list[str]]:
        """Reconcile stale leases and orphan directories after recovery."""
        return self.workspaces.reconcile_orphans(
            workspace_parent,
            active_execution_ids=active_execution_ids,
            archive_callback=archive_callback,
        )

    @contextmanager
    def edit(
        self,
        parent: Snapshot,
        scope: ScopeGuard,
        *,
        workspace_parent: Path | None = None,
        allow_readonly_hardlink: bool = False,
        on_before_release=None,
    ) -> Iterator[CandidateDirectory]:
        managed = self.provision_workspace(
            parent,
            scope,
            workspace_parent=workspace_parent,
            allow_readonly_hardlink=allow_readonly_hardlink,
        )
        try:
            yield CandidateDirectory(
                managed.path,
                parent.snapshot_id,
                scope,
                lease_id=managed.lease.lease_id,
                stat_index_path=managed.stat_index_path,
            )
        finally:
            self.release_workspace(managed.lease.lease_id, archive_callback=on_before_release)

    def create_candidate(self, parent: Snapshot, workspace: CandidateDirectory, *, validate=None) -> CandidateResult:
        """Validate incremental changes against ScopeGuard before publishing a V1 candidate."""
        _validate_snapshot(parent)
        if workspace.parent_id != parent.snapshot_id:
            raise SnapshotError("Candidate workspace belongs to a different parent")
        self._check_exclusions(parent.files)
        visible = _visible(parent, workspace.scope, warn=False)
        parent_visible_entries = _manifest_entries(visible)

        stat_index = None
        if workspace.lease_id is not None:
            stat_index = self.workspaces.load_stat_index(workspace.lease_id)

        try:
            after_entries, dirty_bytes, diff = scan_incremental(
                workspace.path,
                parent_visible_entries,
                self._rules,
                stat_index,
                error_cls=SnapshotError,
            )
        except (OSError, ValueError) as exc:
            raise SnapshotError(f"Cannot scan candidate {workspace.path}: {exc}") from exc

        violations = workspace.scope.violations(diff)
        unmanaged = tuple(
            change.path for change in diff if change.kind == "added" and not self._rules.managed(change.path)
        )
        if violations or unmanaged:
            raise ScopeViolation(
                (*unmanaged, *(item.path for item in violations)),
                violations=violations,
                unmanaged_paths=unmanaged,
            )
        if not diff:
            return CandidateResult(None, ())

        combined_files = {path: state for path, state in parent.files.items() if path not in visible}
        for path, entry in after_entries.items():
            if path in dirty_bytes:
                combined_files[path] = FileState(dirty_bytes[path], entry.executable)
            else:
                combined_files[path] = visible[path]

        if validate is not None:
            validate(MappingProxyType(combined_files))

        parent_manifest = self._ensure_cas_for_snapshot(parent)
        for content in dirty_bytes.values():
            self.cas.put_bytes(content)

        combined_entries = {path: entry for path, entry in parent_manifest.files.items() if path not in visible}
        combined_entries.update(after_entries)
        manifest = build_manifest(combined_entries, parent=parent_manifest, error_cls=SnapshotError)
        save_manifest(self.directory, manifest, error_cls=SnapshotError)
        return CandidateResult(
            Snapshot(manifest.snapshot_id, manifest.parent_id, manifest.root_id, combined_files),
            diff,
        )


# Deprecated exception import.
SurfaceViolation = ScopeViolation
