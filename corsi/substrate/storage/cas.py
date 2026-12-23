# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Content-addressed read-only single-file store for V1 snapshots."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import tempfile
from pathlib import Path

from corsi.substrate.storage._archive_storage import sync_directory
from corsi.substrate.storage.hashing import (
    DEFAULT_CHUNK_SIZE,
    stream_copy_and_hash,
    stream_file_sha256,
)

_HEX64 = re.compile(r"[0-9a-f]{64}")


def _check_digest(sha256: str) -> None:
    if not isinstance(sha256, str) or _HEX64.fullmatch(sha256) is None:
        raise ValueError(f"Invalid CAS sha256 identifier: {sha256!r}")


class ContentAddressableStore:
    """Immutable deduplicated object pool under `<run_root>/.corsi-store/objects`."""

    def __init__(self, run_root: str | Path, *, chunk_size: int = DEFAULT_CHUNK_SIZE) -> None:
        self.run_root = Path(run_root)
        self.store_dir = self.run_root / ".corsi-store"
        self.objects_dir = self.store_dir / "objects" / "sha256"
        self.staging_dir = self.store_dir / "staging"
        self.chunk_size = chunk_size

    def ensure_dirs(self) -> None:
        self.objects_dir.mkdir(parents=True, exist_ok=True)
        self.staging_dir.mkdir(parents=True, exist_ok=True)

    def object_path(self, sha256: str) -> Path:
        _check_digest(sha256)
        return self.objects_dir / sha256[:2] / sha256

    @staticmethod
    def relative_object_path(sha256: str) -> str:
        _check_digest(sha256)
        return f".corsi-store/objects/sha256/{sha256[:2]}/{sha256}"

    def exists(self, sha256: str) -> bool:
        path = self.object_path(sha256)
        try:
            info = path.lstat()
        except OSError:
            return False
        return stat.S_ISREG(info.st_mode)

    def verify_object(self, sha256: str, *, expected_size: int | None = None) -> tuple[str, int]:
        path = self.object_path(sha256)
        actual_sha, actual_size = stream_file_sha256(path, chunk_size=self.chunk_size)
        if actual_sha != sha256:
            raise ValueError(f"CAS object digest mismatch for {sha256}: got {actual_sha}")
        if expected_size is not None and actual_size != expected_size:
            raise ValueError(f"CAS object size mismatch for {sha256}: expected {expected_size}, got {actual_size}")
        return actual_sha, actual_size

    def _publish_staged(self, temp: Path, dest: Path, digest: str, size: int) -> None:
        if os.name == "posix":
            os.chmod(temp, 0o444)
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(temp, dest)
        except FileExistsError:
            self.verify_object(digest, expected_size=size)
            return
        sync_directory(dest.parent)

    def put_bytes(self, content: bytes) -> tuple[str, int]:
        """Store raw bytes in the read-only CAS and return `(sha256, size)`."""
        if not isinstance(content, bytes):
            raise TypeError("CAS content must be bytes")
        digest = hashlib.sha256(content).hexdigest()
        size = len(content)
        dest = self.object_path(digest)
        if self.exists(digest):
            self.verify_object(digest, expected_size=size)
            return digest, size

        self.ensure_dirs()
        temp: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.staging_dir, prefix=".cas-", delete=False) as stream:
                temp = Path(stream.name)
                if content:
                    stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            self._publish_staged(temp, dest, digest, size)
            return digest, size
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    def put_file(self, source: Path) -> tuple[str, int]:
        """Stream a regular file into the read-only CAS without buffering full bytes."""
        src = Path(source)
        digest, size = stream_file_sha256(src, chunk_size=self.chunk_size)
        dest = self.object_path(digest)
        if self.exists(digest):
            self.verify_object(digest, expected_size=size)
            return digest, size

        self.ensure_dirs()
        fd, raw_temp = tempfile.mkstemp(prefix=".cas-", dir=str(self.staging_dir))
        os.close(fd)
        temp = Path(raw_temp)
        temp.unlink(missing_ok=True)
        try:
            copied_sha, copied_size = stream_copy_and_hash(src, temp, chunk_size=self.chunk_size, fsync=True)
            if (copied_sha, copied_size) != (digest, size):
                raise ValueError(f"Source file changed while copying into CAS: {src}")
            self._publish_staged(temp, dest, digest, size)
            return digest, size
        finally:
            temp.unlink(missing_ok=True)

    def read_bytes(
        self,
        sha256: str,
        *,
        expected_size: int | None = None,
        verify: bool = True,
    ) -> bytes:
        """Read and verify CAS object bytes without following symlinks."""
        path = self.object_path(sha256)
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode):
            raise ValueError(f"Expected regular CAS object without symlinks: {path}")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags, mode=0o444), "rb") as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
                raise ValueError(f"CAS object changed during read: {path}")
            data = stream.read()
        if expected_size is not None and len(data) != expected_size:
            raise ValueError(f"CAS object size mismatch for {sha256}: expected {expected_size}, got {len(data)}")
        if verify and hashlib.sha256(data).hexdigest() != sha256:
            raise ValueError(f"CAS object digest mismatch for {sha256}")
        return data
