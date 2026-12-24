#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared Git, path, and atomic file helpers for UT/ST test selection scripts."""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import tempfile
from pathlib import Path, PurePosixPath

DEFAULT_LOCAL_JOBS_CAP = 8


def git_executable() -> str:
    """Resolve the absolute git executable path."""
    executable = shutil.which("git")
    if executable is None:
        raise FileNotFoundError("git executable not found")
    return str(Path(executable).absolute())


def run_git(root: Path, *args: str) -> bytes:
    """Execute a git command inside root and return raw stdout bytes."""
    return subprocess.check_output([git_executable(), *args], cwd=root, stderr=subprocess.PIPE)


def split_nul(data: bytes) -> list[str]:
    """Decode NUL-delimited Git output records."""
    return [os.fsdecode(part) for part in data.split(b"\0")[:-1]]


def git_resolve(root: Path, rev: str) -> str:
    """Resolve a git revision to its 40-char commit SHA."""
    return run_git(root, "rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}").decode().strip()


def parse_name_status_records(raw: bytes, *, keep_copy_source: bool = False) -> list[tuple[str, str]]:
    """Parse `git diff --name-status -z -M` output into (status, path) pairs."""
    tokens = iter(split_nul(raw))
    records: list[tuple[str, str]] = []
    for status in tokens:
        path = next(tokens)
        if status.startswith("R"):
            records.append(("D", path))
            records.append(("A", next(tokens)))
        elif status.startswith("C"):
            if keep_copy_source:
                records.append(("M", path))
            records.append(("A", next(tokens)))
        else:
            records.append((status[:1], path))
    return records


def is_readme_file(path: str) -> bool:
    """Return True if path is a README Markdown file (README.md or README.<lang>.md)."""
    name = PurePosixPath(path).name
    return name == "README.md" or (name.startswith("README.") and name.endswith(".md"))


def is_test_file(path: str, prefix: str) -> bool:
    """Return True if path is a pytest file directly matching prefix."""
    name = PurePosixPath(path).name
    is_test_name = name.startswith("test_") or name.endswith("_test.py")
    return path.startswith(prefix) and name.endswith(".py") and is_test_name


def default_local_jobs() -> int:
    """Return the default local pytest-xdist worker count."""
    return min(DEFAULT_LOCAL_JOBS_CAP, os.cpu_count() or 1)


def has_xdist() -> bool:
    """Return True when pytest-xdist is importable."""
    return importlib.util.find_spec("xdist") is not None


def atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 text via a same-directory temporary file and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as output:
            tmp_name = output.name
            output.write(content)
        os.replace(tmp_name, path)
    except BaseException:
        if tmp_name is not None:
            Path(tmp_name).unlink(missing_ok=True)
        raise
