# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Filesystem checks shared by native adapters; not an OS sandbox."""

from collections.abc import Callable
from pathlib import Path


def is_link(path):
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def checked_directory(
    directory,
    *,
    reject_hardlinks: bool = False,
    allow_readonly_hardlink: Callable[[str], bool] | None = None,
):
    """Reject link aliases before reading candidate or Worker workspace files."""
    directory = Path(directory)
    if is_link(directory):
        raise ValueError("Directory links and junctions are unsupported")
    root = directory.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Expected a directory")
    for path in root.rglob("*"):
        if is_link(path):
            raise ValueError("Symlinks and junctions are unsupported")
        if reject_hardlinks and path.is_file():
            info = path.lstat()
            if info.st_nlink > 1:
                relative = path.relative_to(root).as_posix()
                readonly_allowed = (
                    allow_readonly_hardlink is not None
                    and (info.st_mode & 0o222) == 0
                    and allow_readonly_hardlink(relative)
                )
                if not readonly_allowed:
                    raise ValueError("Hard-linked files are unsupported in Worker workspaces")
    return root
