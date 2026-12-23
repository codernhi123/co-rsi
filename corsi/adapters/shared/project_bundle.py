# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Candidate project bundles crossing the adapter boundary as archive artifacts."""

import hashlib
import io
import tarfile
from pathlib import Path

_PRUNED = frozenset({"__pycache__", ".git", ".venv", "build", ".rsi"})


def digest(data):
    return hashlib.sha256(data).hexdigest()


def pack(directory):
    """Pack one directory tree into a reproducible gzip tar archive."""
    directory = Path(directory)
    if not directory.is_dir():
        raise ValueError(f"Expected a project directory: {directory}")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", format=tarfile.PAX_FORMAT) as archive:
        for path in sorted(directory.rglob("*")):
            relative = path.relative_to(directory)
            if any(part in _PRUNED for part in relative.parts):
                continue
            if path.is_symlink() or not path.is_file():
                continue
            archive.add(str(path), arcname=relative.as_posix(), recursive=False)
    return buffer.getvalue()


def unpack(data, destination):
    """Extract a validated archive; absolute paths and parents are rejected."""
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        members = []
        for member in archive.getmembers():
            parts = Path(member.name).parts
            if not parts:
                continue  # the archive root itself ("./" from tar -C dir .)
            if member.name.startswith("/") or ".." in parts:
                raise ValueError("Bundle contains an unsafe path")
            if not (member.isfile() or member.isdir()):
                raise ValueError("Bundle contains a non-regular entry")
            members.append(member)
        _extract_all(archive, members, destination)
    return destination


def _extract_all(archive, members, destination):
    try:
        archive.extractall(destination, members=members, filter="data")
    except TypeError:  # Python without the extraction filter argument
        archive.extractall(destination, members=members)


def tree_digest(root):
    checksum = hashlib.sha256()
    for path in sorted(Path(root).rglob("*")):
        relative = path.relative_to(root)
        if path.is_file() and not any(p in {".git", "__pycache__"} for p in relative.parts):
            checksum.update(relative.as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return checksum.hexdigest()
