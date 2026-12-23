# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bounded-memory streaming hashing, copy-on-write reflink, and host identity helpers."""

from __future__ import annotations

import ctypes
import errno
import functools
import hashlib
import os
import shutil
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

DEFAULT_CHUNK_SIZE: int = 4 * 1024 * 1024  # 4 MiB

_CLONE_NOFOLLOW = 0x0001
_FICLONE = 0x40049409
_REFLINK_UNSUPPORTED_ERRNOS = frozenset(
    {
        errno.EXDEV,
        errno.EOPNOTSUPP,
        getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
        errno.ENOSYS,
        errno.EINVAL,
    }
)


@contextmanager
def _open_verified_regular(path: Path):
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise ValueError(f"Expected a regular file without symlinks: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    descriptor = os.open(path, flags, mode=0o600)
    with os.fdopen(descriptor, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
            raise ValueError(f"File changed during read: {path}")
        yield stream, opened


def stream_file_sha256(path: Path, *, chunk_size: int = DEFAULT_CHUNK_SIZE) -> tuple[str, int]:
    """Stream a regular non-symlink file in fixed chunks and return `(sha256, byte_size)`."""
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    digest = hashlib.sha256()
    total_bytes = 0
    with _open_verified_regular(Path(path)) as (stream, _):
        while True:
            chunk = stream.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
            total_bytes += len(chunk)
    return digest.hexdigest(), total_bytes


def stream_copy_and_hash(
    src: Path,
    dst: Path,
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    fsync: bool = True,
) -> tuple[str, int]:
    """Copy `src` to new file `dst` in fixed chunks while computing SHA-256."""
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    src_path = Path(src)
    dst_path = Path(dst)
    digest = hashlib.sha256()
    total_bytes = 0
    with _open_verified_regular(src_path) as (reader, _), dst_path.open("xb") as writer:
        while True:
            chunk = reader.read(chunk_size)
            if not chunk:
                break
            if writer.write(chunk) != len(chunk):
                raise OSError(f"Incomplete write to {dst_path}")
            digest.update(chunk)
            total_bytes += len(chunk)
        writer.flush()
        if fsync:
            os.fsync(writer.fileno())
    return digest.hexdigest(), total_bytes


@functools.lru_cache(maxsize=1)
def _darwin_clonefile_fn():
    libc = ctypes.CDLL(None, use_errno=True)
    fn = getattr(libc, "clonefile", None)
    if fn is None:
        return None
    fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
    fn.restype = ctypes.c_int
    return fn


def _try_darwin_reflink(src: Path, dst: Path) -> bool:
    fn = _darwin_clonefile_fn()
    if fn is None:
        return False
    rc = fn(os.fsencode(src), os.fsencode(dst), _CLONE_NOFOLLOW)
    if rc == 0:
        return True
    err = ctypes.get_errno()
    if err == errno.EEXIST:
        raise FileExistsError(errno.EEXIST, os.strerror(err), str(dst))
    if err in _REFLINK_UNSUPPORTED_ERRNOS:
        return False
    raise OSError(err, os.strerror(err), str(dst))


def _try_linux_reflink(src: Path, dst: Path) -> bool:
    import fcntl

    src_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    dst_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    src_fd = os.open(src, src_flags, 0o600)
    try:
        src_stat = os.fstat(src_fd)
        if not stat.S_ISREG(src_stat.st_mode):
            raise ValueError(f"Expected a regular file for reflink: {src}")
        dst_fd = os.open(dst, dst_flags, 0o600)
        try:
            fcntl.ioctl(dst_fd, _FICLONE, src_fd)
            return True
        except OSError as exc:
            os.close(dst_fd)
            dst_fd = -1
            dst.unlink(missing_ok=True)
            if exc.errno in _REFLINK_UNSUPPORTED_ERRNOS:
                return False
            raise
        finally:
            if dst_fd >= 0:
                os.close(dst_fd)
    finally:
        os.close(src_fd)


def try_reflink(src: Path, dst: Path) -> bool:
    """Attempt a filesystem copy-on-write clone from `src` to exclusive `dst`."""
    src_path = Path(src)
    dst_path = Path(dst)
    info = src_path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"Expected a regular file without symlinks: {src_path}")
    if dst_path.exists() or dst_path.is_symlink():
        raise FileExistsError(errno.EEXIST, "Destination already exists", str(dst_path))
    if sys.platform == "darwin":
        return _try_darwin_reflink(src_path, dst_path)
    if sys.platform.startswith("linux"):
        return _try_linux_reflink(src_path, dst_path)
    return False


@functools.lru_cache(maxsize=1)
def host_boot_id() -> str | None:
    """Return an OS boot identifier to guard against cross-reboot PID reuse."""
    linux_boot = Path("/proc/sys/kernel/random/boot_id")
    if linux_boot.is_file():
        try:
            value = linux_boot.read_text(encoding="utf-8").strip()
            return value or None
        except OSError:
            return None
    if sys.platform == "darwin":
        sysctl_bin = shutil.which("sysctl")
        if sysctl_bin is not None:
            proc = subprocess.run([sysctl_bin, "-n", "kern.boottime"], capture_output=True, text=True, check=False)
            if proc.returncode == 0:
                value = proc.stdout.strip()
                return value or None
    return None
