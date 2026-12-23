# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Locate packaged assets and copy Harness seeds."""

import shutil
from pathlib import Path

_AGENT = Path(__file__).resolve().parent
_PACKAGE = _AGENT.parent
_LOCATIONS = {
    "sources": _AGENT / "jiuwenswarm/sources.json",
    "jiuwen-lock": _AGENT / "jiuwenswarm/requirements-linux-py312.lock",
    "framework-project": (
        _PACKAGE.parent / "pyproject.toml"
        if (_PACKAGE.parent / "pyproject.toml").is_file()
        else _PACKAGE / "substrate/container/runtime/pyproject.toml"
    ),
}


def asset(name):
    try:
        path = _LOCATIONS[name]
    except KeyError:
        raise ValueError(f"Unknown Agent asset: {name}") from None
    if not path.is_file():
        raise FileNotFoundError(f"Missing Agent asset: {name}")
    return path


def copy_seed(destination: Path, source: Path) -> Path:
    """Copy a seed tree without importing a backend or following links."""
    source = Path(source)
    if source.is_symlink() or getattr(source, "is_junction", lambda: False)() or not source.is_dir():
        raise ValueError("Agent source must be an existing directory, not a symlink")
    for path in source.rglob("*"):
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            raise ValueError("Symlinks are not supported in Agent sources")
    destination = Path(destination)
    resolved_source, resolved_dest = source.resolve(), destination.resolve()
    if (
        resolved_source == resolved_dest
        or resolved_source in resolved_dest.parents
        or resolved_dest in resolved_source.parents
    ):
        raise ValueError("Agent source and destination must be separate trees")
    shutil.copytree(source, destination, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"))
    return destination
