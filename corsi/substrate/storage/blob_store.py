"""Content-addressed read-only blob store, lightweight workspace guard, and run model catalog."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import stat
import tempfile
import time
import uuid
from collections.abc import Mapping
from pathlib import Path

from filelock import FileLock

from corsi.contracts.model_rsi import ModelCatalogEntry, ModelRef
from corsi.contracts.models import FileState, validate_relative_path
from corsi.substrate.storage._archive_storage import durable_publish, encode_json, sync_directory
from corsi.substrate.storage.hashing import stream_copy_and_hash, stream_file_sha256, try_reflink
from corsi.substrate.storage.pin_store import PinRegistry

FORBIDDEN_SNAPSHOT_EXTENSIONS: tuple[str, ...] = (
    ".safetensors",
    ".bin",
    ".pt",
    ".pth",
    ".ckpt",
    ".gguf",
    ".onnx",
    ".h5",
)
MAX_WORKSPACE_BINARY_BYTES: int = 1024 * 1024  # 1 MiB
MAX_CHECKPOINT_REF_BYTES: int = 16 * 1024  # 16 KiB (typical ModelRef JSON is < 1 KiB)

_MANIFEST_LAYOUT_V1 = "manifest_leaves_v1"
_HEX_CHARS = frozenset("0123456789abcdef")


class LightweightSnapshotViolation(ValueError):
    """Candidate workspace attempted to embed raw model weights instead of a ModelRef."""


class BlobIntegrityError(ValueError):
    """Raised when a blob manifest, leaf, or materialized view fails integrity verification."""

    def __init__(self, message: str, *, blob_sha256: str, rel_path: str | None = None) -> None:
        super().__init__(message)
        self.blob_sha256 = blob_sha256
        self.rel_path = rel_path


def validate_lightweight_model_workspace(files: Mapping[str, FileState | bytes]) -> None:
    """Enforce Rule 1: snapshots never embed raw model binaries or oversized weight blobs."""
    for rel_path, entry in files.items():
        raw = entry.content if isinstance(entry, FileState) else bytes(entry)
        lower = rel_path.lower()
        if any(lower.endswith(ext) for ext in FORBIDDEN_SNAPSHOT_EXTENSIONS):
            raise LightweightSnapshotViolation(
                f"Raw weight file {rel_path!r} is forbidden inside Snapshot; "
                "store weights in BlobStore and reference via model/checkpoint_ref.json"
            )
        if len(raw) > MAX_WORKSPACE_BINARY_BYTES:
            raise LightweightSnapshotViolation(
                f"Workspace file {rel_path!r} ({len(raw)} bytes) exceeds lightweight snapshot "
                f"limit ({MAX_WORKSPACE_BINARY_BYTES} bytes)"
            )
        if rel_path.endswith("checkpoint_ref.json"):
            if len(raw) > MAX_CHECKPOINT_REF_BYTES:
                raise LightweightSnapshotViolation(f"{rel_path!r} ({len(raw)} bytes) exceeds ModelRef pointer cap")
            ModelRef.from_bytes(raw)


def _is_sha256_hex(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in _HEX_CHARS for c in value)


def _validate_sha256(value: object, label: str = "blob sha256") -> str:
    if not _is_sha256_hex(value):
        raise ValueError(f"Invalid {label}: {value!r}")
    return str(value)


def _compute_blob_digest(entries: list[tuple[str, int, str]]) -> tuple[str, int]:
    hasher = hashlib.sha256()
    total_bytes = 0
    for rel, size, leaf_sha in sorted(entries, key=lambda item: item[0]):
        total_bytes += size
        hasher.update(f"{rel}\0{size}\0{leaf_sha}\n".encode())
    return hasher.hexdigest(), total_bytes


def _collect_source_entries(source: Path) -> list[tuple[str, Path, bool]]:
    entries: list[tuple[str, Path, bool]] = []
    for root, dirs, filenames in os.walk(source, followlinks=False):
        dirs.sort()
        root_path = Path(root)
        for dname in dirs:
            dpath = root_path / dname
            dinfo = dpath.lstat()
            if stat.S_ISLNK(dinfo.st_mode):
                raise ValueError(f"Symlinks are forbidden inside BlobStore payloads: {dpath}")
            if not stat.S_ISDIR(dinfo.st_mode):
                raise ValueError(f"Special files are forbidden inside BlobStore payloads: {dpath}")
        if not dirs and not filenames and root_path != source:
            raise ValueError(f"Empty directory is forbidden inside BlobStore payloads: {root_path}")
        rel_root = root_path.relative_to(source)
        for name in sorted(filenames):
            full = root_path / name
            info = full.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise ValueError(f"Symlinks are forbidden inside BlobStore payloads: {full}")
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"Special files are forbidden inside BlobStore payloads: {full}")
            rel = (rel_root / name).as_posix() if rel_root != Path(".") else name
            validate_relative_path(rel)
            executable = bool(info.st_mode & 0o111)
            entries.append((rel, full, executable))
    if not entries:
        raise ValueError(f"Blob source directory is empty: {source}")
    entries.sort(key=lambda item: item[0])
    return entries


def _make_writable_for_remove(tree: Path) -> None:
    if os.name != "posix" or tree.is_symlink() or not tree.exists():
        return
    os.chmod(tree, stat.S_IRWXU)
    for root, dirs, _ in os.walk(tree, topdown=True, followlinks=False):
        os.chmod(root, stat.S_IRWXU)
        for dname in dirs:
            dpath = Path(root) / dname
            if not dpath.is_symlink():
                os.chmod(dpath, stat.S_IRWXU)


def _remove_path(path: Path) -> None:
    if path.is_symlink():
        path.unlink()
    elif path.exists():
        if path.is_dir():
            _make_writable_for_remove(path)
            shutil.rmtree(path)
        else:
            path.unlink()


def _is_valid_manifest_header(manifest: object, blob_sha256: str) -> bool:
    if not isinstance(manifest, dict):
        return False
    return (
        manifest.get("schema_version") == 1
        and manifest.get("layout") == _MANIFEST_LAYOUT_V1
        and manifest.get("blob_sha256") == blob_sha256
    )


def _is_valid_leaf_meta(meta: object) -> bool:
    if not isinstance(meta, dict):
        return False
    leaf_sha = meta.get("sha256")
    size = meta.get("size")
    executable = meta.get("executable")
    valid_size = not isinstance(size, bool) and isinstance(size, int) and size >= 0
    return _is_sha256_hex(leaf_sha) and valid_size and isinstance(executable, bool)


def _is_ready_view(view_dir: Path, marker_path: Path) -> bool:
    view_ok = not view_dir.is_symlink() and view_dir.is_dir()
    marker_ok = not marker_path.is_symlink() and marker_path.is_file()
    return view_ok and marker_ok


class BlobStore:
    """Immutable leaf-deduplicated content-addressed store for model weights and adapters."""

    def __init__(self, root: str | Path, *, run_id: str | None = None) -> None:
        self.root = Path(root).resolve()
        self.run_id = run_id
        self.store_dir = self.root / ".corsi-store"
        self.leaves_dir = self.store_dir / "leaves" / "sha256"
        self.manifests_dir = self.store_dir / "manifests" / "sha256"
        self.view_markers_dir = self.store_dir / "view-markers"
        self.staging_dir = self.store_dir / "staging"
        self.views_dir = self.root / "views" / "sha256"
        self.pins = PinRegistry(self.store_dir / "pins.json", run_id=run_id)
        for directory in (
            self.leaves_dir,
            self.manifests_dir,
            self.view_markers_dir,
            self.staging_dir,
            self.views_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

    def _leaf_path(self, leaf_sha256: str) -> Path:
        sha = _validate_sha256(leaf_sha256, "leaf sha256")
        return self.leaves_dir / sha[:2] / sha

    def _manifest_path(self, blob_sha256: str) -> Path:
        sha = _validate_sha256(blob_sha256, "blob sha256")
        return self.manifests_dir / sha[:2] / f"{sha}.json"

    def _view_dir(self, blob_sha256: str) -> Path:
        sha = _validate_sha256(blob_sha256, "blob sha256")
        return self.views_dir / sha[:2] / sha

    def _view_marker_path(self, blob_sha256: str) -> Path:
        sha = _validate_sha256(blob_sha256, "blob sha256")
        return self.view_markers_dir / f"{sha}.ready"

    def exists(self, blob_sha256: str) -> bool:
        return self._manifest_path(blob_sha256).is_file()

    def _ensure_leaf(self, source_file: Path, rel_path: str) -> tuple[str, int]:
        leaf_sha, file_size = stream_file_sha256(source_file)
        leaf_path = self._leaf_path(leaf_sha)
        if leaf_path.exists() or leaf_path.is_symlink():
            linfo = leaf_path.lstat()
            if stat.S_ISLNK(linfo.st_mode) or not stat.S_ISREG(linfo.st_mode) or linfo.st_size != file_size:
                raise BlobIntegrityError(
                    f"Existing leaf corrupted for {rel_path!r} ({leaf_sha})",
                    blob_sha256=leaf_sha,
                    rel_path=rel_path,
                )
            return leaf_sha, file_size

        leaf_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_leaf = self.staging_dir / f".leaf-{uuid.uuid4().hex}"
        try:
            copied_sha, copied_size = stream_copy_and_hash(source_file, tmp_leaf, fsync=True)
            if (copied_sha, copied_size) != (leaf_sha, file_size):
                raise ValueError(f"Source file changed during publish for {rel_path!r}: {source_file}")
            if os.name == "posix":
                os.chmod(tmp_leaf, 0o444)
            try:
                os.link(tmp_leaf, leaf_path)
            except FileExistsError:
                try:
                    existing_sha, existing_size = stream_file_sha256(leaf_path)
                except (OSError, ValueError) as exc:
                    raise BlobIntegrityError(
                        f"Existing leaf corrupted for {rel_path!r} ({leaf_sha}): {exc}",
                        blob_sha256=leaf_sha,
                        rel_path=rel_path,
                    ) from exc
                if (existing_sha, existing_size) != (leaf_sha, file_size):
                    raise BlobIntegrityError(
                        f"Existing leaf checksum mismatch for {rel_path!r} ({leaf_sha})",
                        blob_sha256=leaf_sha,
                        rel_path=rel_path,
                    ) from None
            sync_directory(leaf_path.parent)
        finally:
            tmp_leaf.unlink(missing_ok=True)
        return leaf_sha, file_size

    def put_directory(self, source_dir: str | Path) -> tuple[str, int]:
        """Atomically publish a directory into deduplicated leaves and a V1 manifest."""
        source_input = Path(source_dir)
        if source_input.is_symlink():
            raise ValueError(f"Symlinks are forbidden inside BlobStore payloads: {source_input}")
        source = source_input.resolve()
        if not source.is_dir():
            raise FileNotFoundError(f"Blob source directory does not exist: {source_dir}")

        entries = _collect_source_entries(source)
        digest_entries: list[tuple[str, int, str]] = []
        manifest_files: dict[str, dict[str, object]] = {}
        for rel, full, executable in entries:
            leaf_sha, file_size = self._ensure_leaf(full, rel)
            digest_entries.append((rel, file_size, leaf_sha))
            manifest_files[rel] = {
                "sha256": leaf_sha,
                "size": file_size,
                "executable": executable,
            }

        blob_sha256, total_bytes = _compute_blob_digest(digest_entries)
        manifest_path = self._manifest_path(blob_sha256)
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest = {
            "schema_version": 1,
            "layout": _MANIFEST_LAYOUT_V1,
            "blob_sha256": blob_sha256,
            "total_bytes": total_bytes,
            "files": manifest_files,
        }
        try:
            durable_publish(manifest_path, encode_json(manifest), replace=False)
        except ValueError as exc:
            raise BlobIntegrityError(
                f"Corrupted existing manifest for {blob_sha256}: {exc}",
                blob_sha256=blob_sha256,
            ) from exc
        return blob_sha256, total_bytes

    def put_bytes(self, content: bytes, *, filename: str = "payload.bin") -> tuple[str, int]:
        """Store a single byte payload inside an immutable blob directory."""
        if "/" in filename or "\\" in filename or filename.startswith("."):
            raise ValueError(f"Invalid blob filename: {filename!r}")
        temp = Path(tempfile.mkdtemp(prefix="bytes-", dir=str(self.staging_dir)))
        try:
            (temp / filename).write_bytes(content)
            return self.put_directory(temp)
        finally:
            shutil.rmtree(temp, ignore_errors=True)

    def _load_and_validate_manifest(self, blob_sha256: str) -> dict[str, dict[str, object]]:
        _validate_sha256(blob_sha256, "blob sha256")
        manifest_path = self._manifest_path(blob_sha256)
        if not manifest_path.exists() and not manifest_path.is_symlink():
            raise FileNotFoundError(f"Missing blob in BlobStore: {blob_sha256}")
        if manifest_path.is_symlink() or not manifest_path.is_file():
            raise BlobIntegrityError(f"Corrupted blob manifest identity: {blob_sha256}", blob_sha256=blob_sha256)
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise BlobIntegrityError(
                f"Corrupted blob manifest identity: {blob_sha256}",
                blob_sha256=blob_sha256,
            ) from exc

        if not _is_valid_manifest_header(manifest, blob_sha256):
            raise BlobIntegrityError(f"Corrupted blob manifest identity: {blob_sha256}", blob_sha256=blob_sha256)

        files = manifest.get("files")
        if not isinstance(files, dict) or not files:
            raise BlobIntegrityError(f"Corrupted blob manifest identity: {blob_sha256}", blob_sha256=blob_sha256)

        digest_entries: list[tuple[str, int, str]] = []
        validated_files: dict[str, dict[str, object]] = {}
        for rel, meta in files.items():
            if not isinstance(rel, str) or not isinstance(meta, dict):
                raise BlobIntegrityError(f"Corrupted blob manifest identity: {blob_sha256}", blob_sha256=blob_sha256)
            try:
                validate_relative_path(rel)
            except ValueError as exc:
                raise BlobIntegrityError(
                    f"Corrupted blob manifest path {rel!r}: {blob_sha256}",
                    blob_sha256=blob_sha256,
                    rel_path=rel,
                ) from exc
            if not _is_valid_leaf_meta(meta):
                raise BlobIntegrityError(
                    f"Corrupted blob manifest metadata for {rel!r}: {blob_sha256}",
                    blob_sha256=blob_sha256,
                    rel_path=rel,
                )
            leaf_sha = str(meta["sha256"])
            size = int(meta["size"])
            executable = bool(meta["executable"])
            digest_entries.append((rel, size, leaf_sha))
            validated_files[rel] = {
                "sha256": leaf_sha,
                "size": size,
                "executable": executable,
            }

        recomputed_sha, total_bytes = _compute_blob_digest(digest_entries)
        if recomputed_sha != blob_sha256 or manifest.get("total_bytes") != total_bytes:
            raise BlobIntegrityError(f"Corrupted blob manifest identity: {blob_sha256}", blob_sha256=blob_sha256)
        return validated_files

    def _verify_leaves(self, blob_sha256: str, files: dict[str, dict[str, object]]) -> None:
        for rel, meta in sorted(files.items()):
            leaf_sha = str(meta["sha256"])
            expected_size = int(meta["size"])
            leaf_path = self._leaf_path(leaf_sha)
            if not leaf_path.exists() and not leaf_path.is_symlink():
                raise BlobIntegrityError(
                    f"Blob {blob_sha256} missing file {rel!r}",
                    blob_sha256=blob_sha256,
                    rel_path=rel,
                )
            if leaf_path.is_symlink() or not stat.S_ISREG(leaf_path.lstat().st_mode):
                raise BlobIntegrityError(
                    f"Blob {blob_sha256} invalid leaf for {rel!r}",
                    blob_sha256=blob_sha256,
                    rel_path=rel,
                )
            try:
                actual_sha, actual_size = stream_file_sha256(leaf_path)
            except (OSError, ValueError) as exc:
                raise BlobIntegrityError(
                    f"Blob {blob_sha256} checksum mismatch on {rel!r}: {exc}",
                    blob_sha256=blob_sha256,
                    rel_path=rel,
                ) from exc
            if (actual_sha, actual_size) != (leaf_sha, expected_size):
                raise BlobIntegrityError(
                    f"Blob {blob_sha256} checksum mismatch on {rel!r}",
                    blob_sha256=blob_sha256,
                    rel_path=rel,
                )

    def _verify_view(self, blob_sha256: str, view_dir: Path, files: dict[str, dict[str, object]]) -> None:
        for rel, meta in sorted(files.items()):
            current = view_dir
            parts = rel.split("/")
            for part in parts[:-1]:
                current = current / part
                if not current.exists() and not current.is_symlink():
                    raise BlobIntegrityError(
                        f"Blob {blob_sha256} missing file {rel!r}",
                        blob_sha256=blob_sha256,
                        rel_path=rel,
                    )
                if current.is_symlink() or not stat.S_ISDIR(current.lstat().st_mode):
                    raise BlobIntegrityError(
                        f"Blob {blob_sha256} invalid view directory for {rel!r}",
                        blob_sha256=blob_sha256,
                        rel_path=rel,
                    )

            vpath = view_dir / rel
            if not vpath.exists() and not vpath.is_symlink():
                raise BlobIntegrityError(
                    f"Blob {blob_sha256} missing file {rel!r}",
                    blob_sha256=blob_sha256,
                    rel_path=rel,
                )
            vinfo = vpath.lstat()
            if stat.S_ISLNK(vinfo.st_mode) or not stat.S_ISREG(vinfo.st_mode):
                raise BlobIntegrityError(
                    f"Blob {blob_sha256} invalid view file {rel!r}",
                    blob_sha256=blob_sha256,
                    rel_path=rel,
                )

            leaf_sha = str(meta["sha256"])
            expected_size = int(meta["size"])
            leaf_path = self._leaf_path(leaf_sha)
            linfo = leaf_path.lstat()
            if (vinfo.st_dev, vinfo.st_ino) == (linfo.st_dev, linfo.st_ino) and vinfo.st_size == expected_size:
                continue
            try:
                actual_sha, actual_size = stream_file_sha256(vpath)
            except (OSError, ValueError) as exc:
                raise BlobIntegrityError(
                    f"Blob {blob_sha256} checksum mismatch on {rel!r}: {exc}",
                    blob_sha256=blob_sha256,
                    rel_path=rel,
                ) from exc
            if (actual_sha, actual_size) != (leaf_sha, expected_size):
                raise BlobIntegrityError(
                    f"Blob {blob_sha256} checksum mismatch on {rel!r}",
                    blob_sha256=blob_sha256,
                    rel_path=rel,
                )

    def _populate_view(
        self,
        blob_sha256: str,
        view_dir: Path,
        marker_path: Path,
        files: dict[str, dict[str, object]],
    ) -> None:
        view_dir.parent.mkdir(parents=True, exist_ok=True)
        staging_view: Path | None = Path(
            tempfile.mkdtemp(prefix=f"view-{blob_sha256[:12]}-", dir=str(self.staging_dir))
        )
        try:
            for rel, meta in sorted(files.items()):
                leaf_sha = str(meta["sha256"])
                expected_size = int(meta["size"])
                leaf_path = self._leaf_path(leaf_sha)
                if not leaf_path.exists() or leaf_path.is_symlink() or not stat.S_ISREG(leaf_path.lstat().st_mode):
                    raise BlobIntegrityError(
                        f"Blob {blob_sha256} missing file {rel!r}",
                        blob_sha256=blob_sha256,
                        rel_path=rel,
                    )
                dest = staging_view / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                if not try_reflink(leaf_path, dest):
                    try:
                        os.link(leaf_path, dest)
                    except OSError:
                        copied_sha, copied_size = stream_copy_and_hash(leaf_path, dest, fsync=False)
                        if (copied_sha, copied_size) != (leaf_sha, expected_size):
                            raise BlobIntegrityError(
                                f"Blob {blob_sha256} checksum mismatch on {rel!r}",
                                blob_sha256=blob_sha256,
                                rel_path=rel,
                            ) from None
                if os.name == "posix":
                    os.chmod(dest, 0o555 if meta["executable"] else 0o444)

            if os.name == "posix":
                for root_dir, dirs, _ in os.walk(staging_view, topdown=False, followlinks=False):
                    for dname in dirs:
                        os.chmod(Path(root_dir) / dname, 0o555)

            try:
                staging_view.rename(view_dir)
            except OSError as exc:
                if isinstance(exc, FileExistsError) or exc.errno in (errno.EEXIST, errno.ENOTEMPTY):
                    _remove_path(staging_view)
                    staging_view = None
                else:
                    raise
            else:
                staging_view = None
                if os.name == "posix":
                    os.chmod(view_dir, 0o555)
                sync_directory(view_dir.parent)

            marker_payload = encode_json({"schema_version": 1, "blob_sha256": blob_sha256})
            durable_publish(marker_path, marker_payload, replace=True)
        finally:
            if staging_view is not None and (staging_view.exists() or staging_view.is_symlink()):
                _remove_path(staging_view)

    def resolve(self, blob_sha256: str, *, verify: bool = True) -> Path:
        """Materialize and return the read-only view directory for `blob_sha256`."""
        files = self._load_and_validate_manifest(blob_sha256)
        if verify:
            self._verify_leaves(blob_sha256, files)

        view_dir = self._view_dir(blob_sha256)
        marker_path = self._view_marker_path(blob_sha256)
        if _is_ready_view(view_dir, marker_path):
            if verify:
                self._verify_view(blob_sha256, view_dir, files)
            return view_dir

        lock = FileLock(str(self.view_markers_dir / f"{blob_sha256}.lock"))
        with lock:
            if _is_ready_view(view_dir, marker_path):
                if verify:
                    self._verify_view(blob_sha256, view_dir, files)
                return view_dir
            _remove_path(marker_path)
            _remove_path(view_dir)
            self._populate_view(blob_sha256, view_dir, marker_path, files)
            if verify:
                self._verify_view(blob_sha256, view_dir, files)
        return view_dir

    def list_blobs(self) -> tuple[str, ...]:
        found: list[str] = []
        if not self.manifests_dir.exists():
            return ()
        for prefix_dir in sorted(self.manifests_dir.iterdir()):
            if not prefix_dir.is_dir() or len(prefix_dir.name) != 2:
                continue
            for manifest_file in sorted(prefix_dir.iterdir()):
                if not manifest_file.is_file() or manifest_file.suffix != ".json":
                    continue
                sha = manifest_file.stem
                if _is_sha256_hex(sha) and sha.startswith(prefix_dir.name):
                    found.append(sha)
        return tuple(found)

    def prune_unreferenced(self, keep_shas: set[str]) -> tuple[str, ...]:
        """Remove unreferenced blobs, views, and unreachable leaves while respecting pins."""
        protected = set(keep_shas) | self.pins.pinned_ids("blob", all_runs=True)
        removed: list[str] = []
        for sha in self.list_blobs():
            if sha in protected:
                continue
            self._manifest_path(sha).unlink(missing_ok=True)
            _remove_path(self._view_marker_path(sha))
            _remove_path(self._view_dir(sha))
            removed.append(sha)

        if self.views_dir.exists():
            for prefix_dir in sorted(self.views_dir.iterdir()):
                if not prefix_dir.is_dir() or len(prefix_dir.name) != 2:
                    continue
                for view_entry in sorted(prefix_dir.iterdir()):
                    sha = view_entry.name
                    if _is_sha256_hex(sha) and sha not in protected and not self.exists(sha):
                        _remove_path(self._view_marker_path(sha))
                        _remove_path(view_entry)

        referenced_leaves: set[str] = set()
        for sha in self.list_blobs():
            manifest_path = self._manifest_path(sha)
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            files = manifest.get("files")
            if isinstance(files, dict):
                for meta in files.values():
                    if isinstance(meta, dict) and isinstance(meta.get("sha256"), str):
                        referenced_leaves.add(meta["sha256"])

        if self.leaves_dir.exists():
            for prefix_dir in sorted(self.leaves_dir.iterdir()):
                if not prefix_dir.is_dir():
                    continue
                for leaf_entry in sorted(prefix_dir.iterdir()):
                    if leaf_entry.name not in referenced_leaves:
                        _remove_path(leaf_entry)

        return tuple(removed)


class ReadOnlyModelCatalog:
    """Read-only projection exposed to Diagnose and Optimize operators."""

    def __init__(
        self,
        entries: tuple[ModelCatalogEntry, ...],
        blob_store: BlobStore | None = None,
    ) -> None:
        self._entries = tuple(entries)
        self._by_id = {entry.model_ref.model_id: entry for entry in self._entries}
        self._by_snapshot = {entry.snapshot_id: entry for entry in self._entries if entry.snapshot_id is not None}
        self._blob_store = blob_store

    def list_entries(self, *, promoted_only: bool = False) -> tuple[ModelCatalogEntry, ...]:
        if promoted_only:
            return tuple(e for e in self._entries if e.promoted)
        return self._entries

    def get(self, model_id: str) -> ModelCatalogEntry | None:
        return self._by_id.get(model_id)

    def get_by_snapshot(self, snapshot_id: str) -> ModelCatalogEntry | None:
        return self._by_snapshot.get(snapshot_id)

    def select_complementary(
        self,
        slice_keys: tuple[str, ...],
        *,
        top_k: int = 2,
        include_unpromoted: bool = True,
    ) -> tuple[ModelCatalogEntry, ...]:
        """Pick distinct historical models maximizing specialized slice coverage for merging."""
        pool = [e for e in self._entries if (include_unpromoted or e.promoted) and e.model_ref.slice_scores_summary]
        if not pool or top_k <= 0:
            return ()
        selected: list[ModelCatalogEntry] = []
        seen_ids: set[str] = set()
        target_slices = list(slice_keys) or sorted({k for e in pool for k in e.model_ref.slice_scores_summary})
        for skey in target_slices:
            ranked = sorted(
                pool,
                key=lambda e, _skey=skey: (
                    e.model_ref.slice_scores_summary.get(_skey, -1.0),
                    1 if e.promoted else 0,
                    e.recorded_at,
                ),
                reverse=True,
            )
            for candidate in ranked:
                mid = candidate.model_ref.model_id
                if mid not in seen_ids:
                    selected.append(candidate)
                    seen_ids.add(mid)
                    break
            if len(selected) >= top_k:
                break
        if len(selected) < top_k:
            for candidate in reversed(pool):
                mid = candidate.model_ref.model_id
                if mid not in seen_ids:
                    selected.append(candidate)
                    seen_ids.add(mid)
                if len(selected) >= top_k:
                    break
        return tuple(selected[:top_k])

    def resolve_blob_path(self, blob_sha256: str, *, verify: bool = True) -> Path:
        if self._blob_store is None:
            raise RuntimeError("BlobStore is not bound to this ModelCatalog view")
        return self._blob_store.resolve(blob_sha256, verify=verify)


class ModelCatalog:
    """Substrate-managed durable registry of historical models across branches of a run."""

    def __init__(
        self,
        catalog_path: str | Path,
        blob_store: BlobStore | None = None,
        *,
        run_id: str | None = None,
    ) -> None:
        self.path = Path(catalog_path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.blob_store = blob_store
        self.run_id = run_id if run_id is not None else (blob_store.run_id if blob_store is not None else None)

    def _load_raw(self) -> list[ModelCatalogEntry]:
        if not self.path.is_file():
            return []
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        return [ModelCatalogEntry.from_dict(row) for row in payload.get("entries", [])]

    def _save_raw(self, entries: list[ModelCatalogEntry]) -> None:
        payload = dict(
            schema_version=1,
            entries=[entry.to_dict() for entry in entries],
        )
        durable_publish(self.path, encode_json(payload), replace=True)

    def _pin_promoted_entry(self, entry: ModelCatalogEntry) -> None:
        if entry.promoted and self.blob_store is not None and entry.model_ref.blob_sha256 is not None:
            self.blob_store.pins.pin(
                "blob",
                entry.model_ref.blob_sha256,
                reason="promoted",
                owner=f"model:{entry.model_ref.model_id}",
                run_id=self.run_id,
            )

    def register(
        self,
        model_ref: ModelRef,
        *,
        snapshot_id: str | None = None,
        attempt_id: str | None = None,
        promoted: bool = False,
        val_metrics: dict[str, float] | None = None,
    ) -> ModelCatalogEntry:
        with FileLock(str(self.path) + ".lock"):
            entries = self._load_raw()
            now = time.time()
            updated: list[ModelCatalogEntry] = []
            replaced = False
            new_entry = ModelCatalogEntry(
                model_ref=model_ref,
                snapshot_id=snapshot_id,
                attempt_id=attempt_id,
                promoted=promoted,
                val_metrics=dict(val_metrics or {}),
                recorded_at=now,
            )
            for existing in entries:
                if existing.model_ref.model_id == model_ref.model_id:
                    merged = ModelCatalogEntry(
                        model_ref=model_ref,
                        snapshot_id=snapshot_id or existing.snapshot_id,
                        attempt_id=attempt_id or existing.attempt_id,
                        promoted=promoted or existing.promoted,
                        val_metrics=dict(val_metrics) if val_metrics is not None else existing.val_metrics,
                        recorded_at=existing.recorded_at or now,
                    )
                    updated.append(merged)
                    new_entry = merged
                    replaced = True
                else:
                    updated.append(existing)
            if not replaced:
                updated.append(new_entry)
            self._save_raw(updated)
        self._pin_promoted_entry(new_entry)
        return new_entry

    def bind_snapshot(
        self,
        model_id: str,
        snapshot_id: str,
        *,
        attempt_id: str | None = None,
    ) -> None:
        with FileLock(str(self.path) + ".lock"):
            entries = self._load_raw()
            changed = False
            updated: list[ModelCatalogEntry] = []
            for entry in entries:
                if entry.model_ref.model_id == model_id:
                    updated.append(
                        ModelCatalogEntry(
                            model_ref=entry.model_ref,
                            snapshot_id=snapshot_id,
                            attempt_id=attempt_id or entry.attempt_id,
                            promoted=entry.promoted,
                            val_metrics=entry.val_metrics,
                            recorded_at=entry.recorded_at,
                        )
                    )
                    changed = True
                else:
                    updated.append(entry)
            if changed:
                self._save_raw(updated)

    def mark_promoted(
        self,
        snapshot_id: str,
        val_metrics: dict[str, float] | None = None,
        *,
        keep_rejected_for_merge: int | None = None,
    ) -> None:
        promoted_entries: list[ModelCatalogEntry] = []
        with FileLock(str(self.path) + ".lock"):
            entries = self._load_raw()
            updated: list[ModelCatalogEntry] = []
            for entry in entries:
                if entry.snapshot_id == snapshot_id:
                    promoted_entry = ModelCatalogEntry(
                        model_ref=entry.model_ref,
                        snapshot_id=entry.snapshot_id,
                        attempt_id=entry.attempt_id,
                        promoted=True,
                        val_metrics=dict(val_metrics or entry.val_metrics),
                        recorded_at=entry.recorded_at,
                    )
                    updated.append(promoted_entry)
                    promoted_entries.append(promoted_entry)
                else:
                    updated.append(entry)
            self._save_raw(updated)
        for promoted_entry in promoted_entries:
            self._pin_promoted_entry(promoted_entry)
        if keep_rejected_for_merge is not None and self.blob_store is not None:
            self.prune_rejected_blobs(keep_latest_rejected=keep_rejected_for_merge)

    def prune_rejected_blobs(self, *, keep_latest_rejected: int = 3) -> tuple[str, ...]:
        if self.blob_store is None:
            return ()
        entries = self._load_raw()
        keep_shas: set[str] = set()
        rejected_with_blobs: list[ModelCatalogEntry] = []
        for entry in entries:
            sha = entry.model_ref.blob_sha256
            if sha is None:
                continue
            if entry.promoted:
                keep_shas.add(sha)
            else:
                rejected_with_blobs.append(entry)
        for entry in rejected_with_blobs[-keep_latest_rejected:] if keep_latest_rejected > 0 else ():
            if entry.model_ref.blob_sha256:
                keep_shas.add(entry.model_ref.blob_sha256)
        return self.blob_store.prune_unreferenced(keep_shas)

    def read_view(self) -> ReadOnlyModelCatalog:
        return ReadOnlyModelCatalog(tuple(self._load_raw()), blob_store=self.blob_store)
