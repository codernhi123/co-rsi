# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Lightweight V1 TreeManifest schema, canonical identity, and atomic persistence."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from corsi.contracts.models import validate_relative_path
from corsi.substrate.storage._archive_storage import sync_directory

MANIFEST_SCHEMA_VERSION = 1
_HEX64 = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class ManifestFileEntry:
    """Content pointer and executable bit for one file inside a V1 TreeManifest."""

    sha256: str
    size: int
    executable: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.sha256, str) or _HEX64.fullmatch(self.sha256) is None:
            raise ValueError(f"Invalid ManifestFileEntry sha256: {self.sha256!r}")
        if isinstance(self.size, bool) or not isinstance(self.size, int) or self.size < 0:
            raise ValueError(f"Invalid ManifestFileEntry size: {self.size!r}")
        if not isinstance(self.executable, bool):
            raise TypeError("ManifestFileEntry.executable must be a boolean")

    def to_dict(self) -> dict[str, Any]:
        return {
            "executable": self.executable,
            "sha256": self.sha256,
            "size": self.size,
        }


@dataclass(frozen=True)
class TreeManifest:
    """Immutable V1 snapshot manifest referencing CAS objects without embedded file bytes."""

    snapshot_id: str
    parent_id: str | None
    root_id: str
    files: Mapping[str, ManifestFileEntry]
    schema_version: int = MANIFEST_SCHEMA_VERSION

    def __post_init__(self) -> None:
        entries = dict(self.files)
        for path, entry in entries.items():
            validate_relative_path(path)
            if not isinstance(entry, ManifestFileEntry):
                raise TypeError(f"Expected ManifestFileEntry for {path!r}")
        object.__setattr__(self, "files", MappingProxyType(entries))


def canonical_json(data: dict[str, Any]) -> bytes:
    """Encode deterministic compact UTF-8 JSON for manifest hashing and storage."""
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def check_hex64_id(value: object, *, error_cls: type[Exception] = ValueError) -> None:
    if not isinstance(value, str) or _HEX64.fullmatch(value) is None:
        raise error_cls(f"Invalid snapshot identifier: {value!r}")


def _file_records(entries: Mapping[str, ManifestFileEntry]) -> dict[str, dict[str, Any]]:
    return {path: entry.to_dict() for path, entry in entries.items()}


def compute_snapshot_id(
    entries: Mapping[str, ManifestFileEntry],
    parent_id: str | None,
    root_id: str | None,
) -> str:
    """Compute canonical V1 TreeManifest SHA-256 identity."""
    payload: dict[str, Any] = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "files": _file_records(entries),
        "parent_id": parent_id,
    }
    if parent_id is not None:
        payload["root_id"] = root_id
    return hashlib.sha256(canonical_json(payload)).hexdigest()


def validate_manifest(manifest: TreeManifest, *, error_cls: type[Exception] = ValueError) -> None:
    """Verify schema version, ancestry invariants, path prefix invariants, and ID."""
    if isinstance(manifest.schema_version, bool) or manifest.schema_version != MANIFEST_SCHEMA_VERSION:
        raise error_cls(f"Unsupported snapshot schema_version: {manifest.schema_version!r}")
    check_hex64_id(manifest.snapshot_id, error_cls=error_cls)
    check_hex64_id(manifest.root_id, error_cls=error_cls)
    if manifest.parent_id is None:
        if manifest.root_id != manifest.snapshot_id:
            raise error_cls("Root snapshot must reference itself as root_id")
    else:
        check_hex64_id(manifest.parent_id, error_cls=error_cls)
        if manifest.snapshot_id in (manifest.parent_id, manifest.root_id):
            raise error_cls("Successor cannot be its own parent or root")
    for path in manifest.files:
        for ancestor in Path(path).parents:
            if ancestor.as_posix() in manifest.files:
                raise error_cls(f"File/directory path conflict: {path}")
    if compute_snapshot_id(manifest.files, manifest.parent_id, manifest.root_id) != manifest.snapshot_id:
        raise error_cls("Snapshot content or ancestry does not match its identifier")


def build_manifest(
    entries: Mapping[str, ManifestFileEntry],
    *,
    parent: TreeManifest | None = None,
    error_cls: type[Exception] = ValueError,
) -> TreeManifest:
    """Construct and validate a V1 TreeManifest from CAS entries and optional parent."""
    copied = dict(entries)
    if parent is not None:
        validate_manifest(parent, error_cls=error_cls)
    parent_id = parent.snapshot_id if parent is not None else None
    root_id = parent.root_id if parent is not None else None
    snapshot_id = compute_snapshot_id(copied, parent_id, root_id)
    manifest = TreeManifest(
        snapshot_id=snapshot_id,
        parent_id=parent_id,
        root_id=root_id or snapshot_id,
        files=copied,
        schema_version=MANIFEST_SCHEMA_VERSION,
    )
    validate_manifest(manifest, error_cls=error_cls)
    return manifest


def encode_manifest(manifest: TreeManifest) -> bytes:
    """Serialize a validated TreeManifest to canonical JSON bytes."""
    record = {
        "schema_version": manifest.schema_version,
        "snapshot_id": manifest.snapshot_id,
        "parent_id": manifest.parent_id,
        "root_id": manifest.root_id,
        "files": _file_records(manifest.files),
    }
    return canonical_json(record)


def _unique_object(pairs: list[tuple[str, object]], *, error_cls: type[Exception]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise error_cls(f"Duplicate JSON field: {key}")
        result[key] = value
    return result


def decode_manifest(
    raw: bytes,
    *,
    expected_id: str | None = None,
    error_cls: type[Exception] = ValueError,
) -> TreeManifest:
    """Decode and strictly validate a V1 TreeManifest (rejecting V0.x Base64 JSON)."""
    try:
        data = json.loads(raw, object_pairs_hook=lambda pairs: _unique_object(pairs, error_cls=error_cls))
        expected_keys = {"schema_version", "snapshot_id", "parent_id", "root_id", "files"}
        if not isinstance(data, dict) or set(data) != expected_keys:
            raise error_cls("Invalid snapshot record fields")
        if type(data["schema_version"]) is not int or data["schema_version"] != MANIFEST_SCHEMA_VERSION:
            raise error_cls(f"Unsupported snapshot schema_version: {data['schema_version']!r}")
        if not isinstance(data["files"], dict):
            raise error_cls("Snapshot files must be a path-indexed object")
        entries: dict[str, ManifestFileEntry] = {}
        for path, entry in data["files"].items():
            if not isinstance(entry, dict) or set(entry) != {"sha256", "size", "executable"}:
                raise error_cls(f"Invalid file record: {path}")
            entries[path] = ManifestFileEntry(
                sha256=entry["sha256"],
                size=entry["size"],
                executable=entry["executable"],
            )
        manifest = TreeManifest(
            snapshot_id=data["snapshot_id"],
            parent_id=data["parent_id"],
            root_id=data["root_id"],
            files=entries,
            schema_version=data["schema_version"],
        )
        validate_manifest(manifest, error_cls=error_cls)
        if expected_id is not None and manifest.snapshot_id != expected_id:
            raise error_cls(f"Stored snapshot identifier does not match filename: {expected_id}")
        return manifest
    except (ValueError, TypeError) as exc:
        if isinstance(exc, error_cls):
            raise
        raise error_cls(f"Invalid snapshot data: {exc}") from exc


def _check_regular_dir(path: Path, *, error_cls: type[Exception]) -> None:
    if not stat.S_ISDIR(path.lstat().st_mode):
        raise error_cls(f"Expected a directory without symlinks: {path}")


def _read_manifest_bytes(directory: Path, snapshot_id: str, *, error_cls: type[Exception]) -> bytes:
    check_hex64_id(snapshot_id, error_cls=error_cls)
    _check_regular_dir(directory, error_cls=error_cls)
    path = directory / f"{snapshot_id}.json"
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise error_cls(f"Expected a regular file without symlinks: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags, mode=0o600), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
            raise error_cls(f"File changed during capture: {path}")
        return stream.read()


def load_manifest(
    directory: Path,
    snapshot_id: str,
    *,
    error_cls: type[Exception] = ValueError,
) -> TreeManifest:
    """Load and validate a lightweight V1 TreeManifest from `<directory>/<snapshot_id>.json`."""
    check_hex64_id(snapshot_id, error_cls=error_cls)
    try:
        raw = _read_manifest_bytes(directory, snapshot_id, error_cls=error_cls)
    except OSError as exc:
        raise error_cls(f"Cannot load snapshot {snapshot_id}: {exc}") from exc
    return decode_manifest(raw, expected_id=snapshot_id, error_cls=error_cls)


def save_manifest(
    directory: Path,
    manifest: TreeManifest,
    *,
    error_cls: type[Exception] = ValueError,
) -> TreeManifest:
    """Atomically publish a validated V1 TreeManifest via fsync + exclusive hardlink."""
    validate_manifest(manifest, error_cls=error_cls)
    _check_regular_dir(directory, error_cls=error_cls)
    destination = directory / f"{manifest.snapshot_id}.json"
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=directory, prefix=".snapshot-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(encode_manifest(manifest))
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, destination)
        except FileExistsError:
            existing = load_manifest(directory, manifest.snapshot_id, error_cls=error_cls)
            if existing != manifest:
                raise error_cls(f"Existing snapshot differs: {manifest.snapshot_id}") from None
        else:
            sync_directory(directory)
        return manifest
    except OSError as exc:
        raise error_cls(f"Cannot save snapshot {manifest.snapshot_id}: {exc}") from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
