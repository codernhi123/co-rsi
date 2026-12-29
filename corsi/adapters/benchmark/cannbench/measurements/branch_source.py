# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read isolated source branches without following links."""

import hashlib
import json
import os
import stat
from pathlib import Path

from corsi.contracts.models import validate_relative_path


def delivery_source_digest(files):
    """Ignore reports and generated Python bytecode when comparing deliveries."""
    project = {}
    for path, data in files.items():
        if not path.startswith("project/") or path == "project/DELIVERY.md":
            continue
        source = Path(path)
        if "__pycache__" in source.parts or source.suffix in {".pyc", ".pyo"}:
            continue
        project[path] = hashlib.sha256(data).hexdigest()
    return hashlib.sha256(json.dumps(project, sort_keys=True).encode()).hexdigest()


def read_branch(root, branch, max_bytes):
    """Open from directory descriptors so branch edits cannot redirect platform reads."""
    files = {}
    remaining = max_bytes
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    root_fd = os.open(root, directory_flags, mode=0o700)
    try:
        branch_fd = os.open(branch, directory_flags, mode=0o700, dir_fd=root_fd)
        try:
            for folder, dirs, names, descriptor in os.fwalk(".", dir_fd=branch_fd):
                for name in dirs:
                    mode = os.stat(name, dir_fd=descriptor, follow_symlinks=False).st_mode
                    if not stat.S_ISDIR(mode):
                        raise ValueError("Branch contains a non-directory entry")
                for name in names:
                    relative = (Path(folder) / name).as_posix()
                    validate_relative_path(relative)
                    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                    with os.fdopen(os.open(name, flags, mode=0o600, dir_fd=descriptor), "rb") as stream:
                        info = os.fstat(stream.fileno())
                        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                            raise ValueError("Branch contains a non-regular or linked file")
                        data = stream.read(remaining + 1)
                    remaining -= len(data)
                    if remaining < 0:
                        raise ValueError("Branch exceeds source size limit")
                    files[relative] = data
        finally:
            os.close(branch_fd)
    finally:
        os.close(root_fd)
    return files
