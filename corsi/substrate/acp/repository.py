# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Text-only ACP callbacks for an explicitly selected private Git checkout."""

import os
import stat
from contextlib import contextmanager
from pathlib import Path

from corsi.contracts.models import validate_relative_path

_MAX_BYTES = 2 * 1024 * 1024


@contextmanager
def _descriptor(path, flags, mode, *, dir_fd=None):
    fd = os.open(path, flags, mode=mode, dir_fd=dir_fd)
    try:
        yield fd
    finally:
        os.close(fd)


def _relative_to_root(root: Path, path: str) -> Path:
    candidate = Path(path)
    if not candidate.is_absolute():
        return candidate
    root_path = Path(root)
    resolved_root = root_path.resolve()
    for base in (root_path, resolved_root):
        try:
            return candidate.relative_to(base)
        except ValueError:
            continue
    for ancestor in reversed(candidate.parents):
        if not ancestor.is_symlink() and ancestor.resolve() == resolved_root:
            return candidate.relative_to(ancestor)
    raise ValueError("Path escapes repository checkout")


@contextmanager
def _file_descriptor(root, path, writing):
    if not isinstance(path, str):
        raise ValueError("Expected a file path")
    relative = _relative_to_root(root, path)
    validate_relative_path(relative.as_posix())
    if any(part.casefold() == ".git" for part in relative.parts):
        raise ValueError("Repository metadata is private")
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with _descriptor(root, directory_flags, 0o700) as directory:
        for part in relative.parts[:-1]:
            with _descriptor(part, directory_flags, 0o700, dir_fd=directory) as child:
                # Keep only the current directory pinned, even for deep paths.
                os.dup2(child, directory, inheritable=False)
        flags = os.O_WRONLY | os.O_CREAT if writing else os.O_RDONLY
        with _descriptor(relative.name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory) as fd:
            yield fd


def repository_file(root: Path, method: str, params):
    """Operate relative to pinned directory descriptors, never following links."""
    writing = method == "fs/write_text_file"
    if not writing and method != "fs/read_text_file":
        raise ValueError("Unsupported repository operation")
    if writing:
        content = params.get("content")
        if not isinstance(content, str) or len(content.encode()) > _MAX_BYTES:
            raise ValueError("Invalid file content")
    with (
        _file_descriptor(root, params.get("path"), writing) as fd,
        os.fdopen(fd, "wb" if writing else "rb", closefd=False) as stream,
    ):
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _MAX_BYTES:
            raise ValueError("Expected a small regular file")
        if writing:
            stream.truncate(0)
            stream.write(content.encode())
            return {}
        offset, limit = params.get("offset", 1), params.get("limit", _MAX_BYTES)
        if not all(type(value) is int and value > 0 for value in (offset, limit)):
            raise ValueError("Invalid line range")
        lines = stream.read(_MAX_BYTES).decode().splitlines(keepends=True)
        start, end = offset - 1, offset - 1 + limit
        return {"content": "".join(lines[start:end])}
