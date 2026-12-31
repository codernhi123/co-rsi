# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Locate the game runtime without importing or launching workspace code."""

import os
import re
import shutil
import subprocess
from importlib import metadata
from pathlib import Path

MIN_NODE_VERSION = "22.13"
_NODE_VERSION_RE = re.compile(r"^v?(\d+(?:\.\d+)*)(?:[-+].*)?$")


def _parse_ascii_version(raw: str) -> tuple[int, ...] | None:
    text = str(raw).strip()
    if not text:
        return None
    parts: list[int] = []
    for token in text.split("."):
        if not token or not token.isascii() or not token.isdigit():
            return None
        parts.append(int(token))
    return tuple(parts)


def read_node_version(executable: str) -> tuple[int, ...] | None:
    """Invoke ``node --version`` and return its parsed ASCII version tuple."""
    try:
        proc = subprocess.run(
            [executable, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    first_line = (proc.stdout or proc.stderr or "").strip().splitlines()
    if not first_line:
        return None
    match = _NODE_VERSION_RE.match(first_line[0].strip())
    if not match:
        return None
    return _parse_ascii_version(match.group(1))


def node_version_satisfies(current: tuple[int, ...] | None, min_version: str) -> bool:
    """Compare a parsed Node version tuple against ``min_version``."""
    if not current:
        return False
    target = _parse_ascii_version(min_version)
    if target is None:
        return False
    width = max(len(current), len(target))
    padded_current = current + (0,) * (width - len(current))
    padded_target = target + (0,) * (width - len(target))
    return padded_current >= padded_target


def _installed_node() -> Path | None:
    try:
        package = metadata.distribution("nodejs-wheel-binaries")
    except metadata.PackageNotFoundError:
        return None
    return Path(package.locate_file("nodejs_wheel/bin/node"))


def resolve_node_executable() -> str | None:
    """Use the operator's explicit choice, then the wheel, then legacy host installs."""
    override = os.environ.get("CORSI_NODE")
    if override:
        path = Path(override)
        if not path.is_absolute() or path.name != "node" or os.pathsep in override:
            return None
        return shutil.which(override)
    installed = _installed_node()
    if installed and shutil.which(str(installed)):
        return str(installed)
    return shutil.which("node")


def game_environment(env: dict[str, str]) -> dict[str, str]:
    """Expose node to the engine and its descendants, preserving the caller's environment filter."""
    executable = resolve_node_executable()
    if not executable:
        raise FileNotFoundError(
            "Game runtime unavailable. Install Node.js (>=22.13), set CORSI_NODE, or run: pip install 'corsi[games]'."
        )
    directory = str(Path(executable).absolute().parent)
    path = env.get("PATH")
    return dict(env, PATH=directory + os.pathsep + path if path else directory)
