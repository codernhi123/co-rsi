# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prepare a fixed Python baseline and atomically publish isolated candidates."""

import asyncio
import hashlib
import io
import json
import os
import shutil
import tarfile
import tempfile
import threading
import time
from pathlib import Path, PurePosixPath

from corsi.harness.jiuwenswarm import environment as fixed_environment
from corsi.harness.jiuwenswarm import release_identity
from corsi.harness.jiuwenswarm.source import (
    CORE_FILE,
    IO_FILE,
    SOURCE_ROOT,
    _python_source,
    source_paths,
    subtree_guard,
    subtree_layout,
)
from corsi.harness.project_source import file_identity
from corsi.harness.source_artifact import sha256_file
from corsi.substrate.json_io import load_json_strict, write_json_atomic
from corsi.substrate.process.command import run_supervised


def tree_identity(root):
    """Hash every published file; reject aliases rather than following links."""
    if Path(root).is_symlink() or not Path(root).is_dir():
        raise ValueError("JiuwenSwarm source root must be a real directory")
    result = {}
    for path in sorted(Path(root).rglob("*")):
        if path.is_symlink():
            raise ValueError("JiuwenSwarm source trees cannot contain symlinks")
        if path.is_file():
            result[path.relative_to(root).as_posix()] = dict(
                sha256=sha256_file(path), executable=bool(path.stat().st_mode & 0o111)
            )
    return result


def _definition():
    return dict(release=release_identity(), packaging="2")


def baseline_files(root, identity):
    manifest = Path(root) / "baseline-files.json"
    if manifest.is_symlink():
        raise ValueError("JiuwenSwarm source manifest cannot be a symlink")
    content = manifest.read_bytes()
    if hashlib.sha256(content).hexdigest() != identity.get("files_sha256"):
        raise ValueError("JiuwenSwarm source manifest differs from its receipt")
    return load_json_strict(content)


def load_environment(directory):
    root = Path(directory).resolve(strict=True)
    if Path(directory).is_symlink() or root.stat().st_mode & 0o077:
        raise ValueError("JiuwenSwarm source environment must be private (0700)")
    receipt = root / "environment.json"
    if receipt.is_symlink():
        raise ValueError("JiuwenSwarm source environment receipt cannot be a symlink")
    identity = load_json_strict(receipt.read_bytes())
    if identity.get("definition") != _definition():
        raise ValueError("JiuwenSwarm source environment definition changed")
    for name in ("upstream", "artifacts", "locks", "artifact-identities"):
        if (root / name).is_symlink() or not (root / name).is_dir():
            raise ValueError("JiuwenSwarm source environment paths changed")
    if tree_identity(root / "upstream") != baseline_files(root, identity):
        raise ValueError("JiuwenSwarm source baseline differs from its receipt")
    return identity


def setup_environment(directory, *, source_cache=None, offline=False, cancelled=lambda: False):
    if os.name != "posix":
        raise ValueError("JiuwenSwarm source preparation requires Linux/POSIX")
    import fcntl

    root = Path(directory).resolve()
    for parent in (root, *root.parents):
        if (parent / "AGENTS.md").is_file() and (parent / "pyproject.toml").is_file():
            raise ValueError("Prepare JiuwenSwarm source outside the CO-RSI worktree")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.stat().st_mode & 0o077:
        raise ValueError("JiuwenSwarm source directory must be private (0700)")
    with (root / "setup.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if (root / "environment.json").exists():
            return dict(load_environment(root), directory=str(root))
        if source_cache is not None and (Path(source_cache) / "backend.json").is_file():
            metadata = fixed_environment.check_environment(source_cache, cancelled=cancelled)
        else:
            metadata = fixed_environment.setup_environment(
                root / "backend", source_cache=source_cache, offline=offline, cancelled=cancelled
            )
        source = Path(metadata["source_dir"])
        listing = run_supervised(["git", "-C", str(source), "ls-files", "-z"], timeout=120, cancelled=cancelled)
        paths = [path for path in listing.split("\0") if path]
        with tempfile.TemporaryDirectory(prefix="prepare-", dir=root) as temporary:
            stage = Path(temporary) / "upstream"
            stage.mkdir()
            for relative in paths:
                if cancelled():
                    raise InterruptedError("JiuwenSwarm source preparation cancelled")
                origin = source / relative
                if origin.is_symlink() or not origin.is_file() or not origin.resolve().is_relative_to(source.resolve()):
                    raise ValueError("Source baseline requires tracked regular files")
                target = stage / SOURCE_ROOT / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(origin, target)
            files = tree_identity(stage)
            if CORE_FILE not in files:
                raise ValueError("Pinned JiuwenSwarm source has no Process CLI entry")
            if (root / "upstream").exists():
                raise ValueError("Unpublished source baseline exists; use a new environment")
            stage.replace(root / "upstream")
            for name in ("artifacts", "locks", "artifact-identities"):
                (root / name).mkdir(exist_ok=True)
            write_json_atomic(root / "baseline-files.json", files)
            identity = dict(definition=_definition(), files_sha256=sha256_file(root / "baseline-files.json"))
            write_json_atomic(root / "environment.json", identity)
        return dict(identity, directory=str(root))


def _layout_overlays(directory, identity, overrides):
    paths = set(source_paths(identity))
    layout = subtree_layout(identity)
    expected = baseline_files(directory, identity)
    if layout is None:
        if set(overrides) != paths:
            raise ValueError("JiuwenSwarm source candidate differs from its declared layout")
    else:
        guard = subtree_guard(layout)
        if (
            paths != {path for path in expected if _python_source(path, guard)}
            or not {CORE_FILE, IO_FILE} <= overrides.keys()
            or any(not _python_source(path, guard) for path in overrides)
        ):
            raise ValueError("JiuwenSwarm source candidate differs from its frozen subtree layout")
        for path in paths - overrides.keys():
            del expected[path]
    for path, data in overrides.items():
        if (layout is None and path not in expected) or not isinstance(data, bytes):
            raise ValueError(f"Invalid JiuwenSwarm source candidate: {path}")
        body = data.decode("utf-8")
        if (layout is None or path in (CORE_FILE, IO_FILE)) and not body.strip():
            raise ValueError(f"Invalid JiuwenSwarm source candidate: {path}")
        expected[path] = dict(expected.get(path, {"executable": False}), sha256=hashlib.sha256(data).hexdigest())
    if layout is not None and any(
        parent.as_posix() in expected for path in expected for parent in PurePosixPath(path).parents
    ):
        raise ValueError("JiuwenSwarm source candidate contains conflicting file and directory paths")
    return expected, overrides


def _candidate(directory, identity, content, deadline, cancelled):
    if os.name != "posix":
        raise ValueError("JiuwenSwarm source publication requires Linux/POSIX")
    import fcntl

    baseline_identity = {key: value for key, value in identity.items() if key not in ("task_image", "source_layout")}
    if load_environment(directory) != baseline_identity:
        raise ValueError("Frozen JiuwenSwarm source environment changed")
    if not isinstance(identity.get("task_image"), str) or not identity["task_image"]:
        raise ValueError("JiuwenSwarm source candidate requires a frozen Task image")
    if "source_layout" in identity and isinstance(content, dict):
        expected, overlays = _layout_overlays(directory, identity, content)
    elif isinstance(content, bytes):
        if not content.decode("utf-8").strip():
            raise ValueError("JiuwenSwarm source candidate is empty")
        expected = baseline_files(directory, identity)
        expected[CORE_FILE] = dict(expected[CORE_FILE], sha256=hashlib.sha256(content).hexdigest())
        overlays = {CORE_FILE: content}
    else:
        prefix = "sources/jiuwenswarm/"
        if CORE_FILE.removeprefix(prefix) not in content:
            raise ValueError("JiuwenSwarm project has no Process CLI entry")
        expected = {prefix + name: state for name, state in file_identity(content).items()}
        overlays = {prefix + name: state.content for name, state in content.items()}
    key = hashlib.sha256(json.dumps(dict(environment=identity, files=expected), sort_keys=True).encode()).hexdigest()
    product = directory / "artifacts" / (key + ".tar.gz")
    receipt = directory / "artifacts" / (key + ".json")
    published = directory / "artifact-identities" / (key + ".json")

    def check():
        if cancelled.is_set():
            raise InterruptedError("JiuwenSwarm source packaging cancelled")
        if time.monotonic() >= deadline:
            raise TimeoutError("JiuwenSwarm source packaging exceeded task deadline")

    lock_path = directory / "locks" / (key + ".lock")
    if any(path.is_symlink() for path in (lock_path, receipt, published)):
        raise ValueError("JiuwenSwarm source publication paths cannot be symlinks")
    with lock_path.open("a") as lock:
        while True:
            check()
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(0.05)
        previous = load_json_strict(published.read_bytes()) if published.exists() else None
        if previous is not None and (previous.get("key") != key or sha256_file(product) != previous.get("sha256")):
            raise ValueError("Previously published JiuwenSwarm source artifact is missing or changed")
        if receipt.exists():
            descriptor = load_json_strict(receipt.read_bytes())
            if descriptor.get("key") != key or sha256_file(product) != descriptor.get("sha256"):
                raise ValueError("Registered JiuwenSwarm source artifact is missing or changed")
            if previous is not None and previous != descriptor:
                raise ValueError("JiuwenSwarm publication identity conflict")
            if previous is None:
                write_json_atomic(published, descriptor)
            return descriptor
        with tempfile.TemporaryDirectory(prefix="candidate-", dir=directory) as temporary:
            archive = Path(temporary) / "runtime.tar.gz"
            with tarfile.open(archive, "w:gz") as stream:
                for relative in sorted(expected):
                    check()
                    origin = directory / "upstream" / relative
                    data = overlays[relative] if relative in overlays else origin.read_bytes()
                    meta = expected.get(relative) or {}
                    if hashlib.sha256(data).hexdigest() != meta["sha256"]:
                        raise ValueError("JiuwenSwarm source changed during packaging")
                    entry = tarfile.TarInfo(relative)
                    entry.size = len(data)
                    entry.mode = 0o755 if meta["executable"] else 0o644
                    stream.addfile(entry, io.BytesIO(data))
            check()
            if product.exists():
                # An orphan can be adopted only after checking its complete tree.
                verify_archive(product, expected)
            else:
                archive.replace(product)
            descriptor = dict(key=key, sha256=sha256_file(product))
            if previous is not None and previous != descriptor:
                raise ValueError("JiuwenSwarm publication identity conflict")
            write_json_atomic(published, descriptor)
            write_json_atomic(receipt, descriptor)
            return descriptor


def verify_archive(archive, expected):
    observed = {}
    with tarfile.open(archive) as stream:
        for item in stream:
            if not item.isfile() or item.name not in expected or item.name in observed:
                raise ValueError("Invalid JiuwenSwarm source archive member")
            observed[item.name] = dict(
                sha256=hashlib.sha256(stream.extractfile(item).read()).hexdigest(), executable=bool(item.mode & 0o111)
            )
    if observed != expected:
        raise ValueError("JiuwenSwarm source archive differs from candidate identity")


async def candidate_artifact(directory, identity, content, timeout):
    stopping = threading.Event()
    job = asyncio.create_task(
        asyncio.to_thread(_candidate, Path(directory), identity, content, time.monotonic() + timeout, stopping)
    )
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        stopping.set()
        await asyncio.gather(job, return_exceptions=True)
        raise
