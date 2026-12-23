# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Snapshot the pinned upstream's regular files, apart from build and runtime state."""

import hashlib
import shutil
import stat
import subprocess
from pathlib import Path

from corsi.contracts.methods import (
    LEGACY_SOURCE_ROOT as LEGACY_SOURCE_ROOT,
)
from corsi.contracts.methods import (
    SOURCE_BACKENDS as SOURCE_BACKENDS,
)
from corsi.contracts.methods import (
    current_source_path as current_source_path,
)
from corsi.contracts.models import FileState, validate_relative_path

PRIVATE_PARTS = (".git", ".venv", "node_modules", "__pycache__", ".dsh-build", "dist", "target", ".env")
PRIVATE_ROOTS = (".corsi", ".codex", ".dsh")


def source_no_access(source_root):
    patterns = (
        tuple(glob for part in PRIVATE_PARTS for glob in (f"**/{part}", f"**/{part}/**"))
        + tuple(glob for part in PRIVATE_ROOTS for glob in (part, f"{part}/**"))
        + ("**/*.pyc", "**/*.pyo")
    )
    scoped_patterns = []
    for root in (source_root, LEGACY_SOURCE_ROOT):
        scoped_patterns.extend(f"{root}/{glob}" for glob in patterns)
    return tuple(scoped_patterns)


def snapshot_source_root(paths, source_root):
    paths = tuple(paths)
    current = any(name == source_root or name.startswith(source_root + "/") for name in paths)
    legacy = any(name == LEGACY_SOURCE_ROOT or name.startswith(LEGACY_SOURCE_ROOT + "/") for name in paths)
    if current and legacy:
        raise ValueError("Candidate contains both current and archived source roots")
    return LEGACY_SOURCE_ROOT if legacy else source_root


def validate_project_path(path):
    validate_relative_path(path)
    parts = path.split("/")
    if set(parts).intersection(PRIVATE_PARTS) or parts[0] in PRIVATE_ROOTS or path.endswith((".pyc", ".pyo")):
        raise ValueError(f"Private path in upstream project: {path}")


def tracked_files(upstream):
    git = shutil.which("git")
    if git is None:
        raise FileNotFoundError("Git is required to list the upstream project's tracked files")
    listing = subprocess.check_output(
        [str(Path(git).absolute()), "-C", str(upstream), "ls-files", "-z"],
        timeout=120,
    ).decode("utf-8")
    for name in listing.split("\0"):
        if not name:
            continue
        validate_project_path(name)
        path = upstream / name
        if path.is_file() and path.resolve() == path:
            yield name


def materialize_project(destination, upstream, source_root, paths=None):
    upstream = Path(upstream).resolve()
    if paths is None:
        paths = tracked_files(upstream)
    for name in paths:
        validate_project_path(name)
        origin = upstream / name
        if origin.resolve() != origin or not origin.is_file():
            raise ValueError(f"Expected regular upstream file: {name}")
        target = destination / source_root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(origin, target)
        target.chmod(0o755 if origin.stat().st_mode & 0o111 else 0o644)


def project_files(files, source_root):
    """Split the upstream namespace from the candidate's peripheral resources."""
    prefix = snapshot_source_root(files, source_root) + "/"
    result = {}
    for name in files:
        if name.startswith(prefix):
            relative = name.removeprefix(prefix)
            validate_project_path(relative)
            result[relative] = files[name]
    return result


def read_project(root, source_root):
    files = {}
    source = root / source_root
    if source.is_symlink() or (source.exists() and not source.is_dir()):
        raise ValueError("Candidate project must be a real directory")
    for path in source.rglob("*"):
        if path.is_symlink():
            raise ValueError(f"Symbolic link in candidate project: {path.relative_to(root)}")
        if path.is_file():
            validate_project_path(path.relative_to(source).as_posix())
            files[path.relative_to(source).as_posix()] = FileState(
                path.read_bytes(),
                bool(path.stat().st_mode & 0o111),
            )
    return files


def file_identity(files):
    result = {}
    for name, state in files.items():
        validate_project_path(name)
        result[name] = dict(sha256=hashlib.sha256(state.content).hexdigest(), executable=state.executable)
    return result


def project_delta(upstream, files):
    baseline = set(tracked_files(upstream))
    removed = baseline - files.keys()
    changed = {}
    for name, state in files.items():
        path = upstream / name
        if path.resolve() != path:
            raise ValueError(f"Candidate project path aliases upstream source: {name}")
        if (
            name not in baseline
            or path.read_bytes() != state.content
            or bool(path.stat().st_mode & 0o111) != state.executable
        ):
            changed[name] = state
    return removed, changed


def apply_project_delta(source, removed, changed):
    for name in sorted(removed):
        path = source / name
        if path.resolve() != path:
            raise ValueError(f"Candidate project path aliases staged source: {name}")
        path.unlink()
        for parent in path.parents:
            if parent == source or any(parent.iterdir()):
                break
            parent.rmdir()
    for name, state in changed.items():
        path = source / name
        if path.resolve() != path:
            raise ValueError(f"Candidate project path aliases staged source: {name}")
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            if not stat.S_ISREG(path.stat().st_mode):
                raise ValueError(f"Candidate project path is not a regular file: {name}")
            path.unlink()
        path.write_bytes(state.content)
        path.chmod(0o755 if state.executable else 0o644)
