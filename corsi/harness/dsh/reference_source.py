# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Freeze the pinned DSH execution sources independently of any candidate."""

import gzip
import os
import re
import stat
from hashlib import sha1, sha256
from io import BytesIO
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from corsi.harness.dsh import release_identity
from corsi.harness.project_source import validate_project_path
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.process.command import run_binary, run_supervised
from corsi.substrate.storage._archive_storage import (
    checked_path,
    durable_publish,
    encode_json,
    ensure_directory,
)

_PACKAGES = (
    "boot",
    "bundle/sdk-minimal",
    "compaction",
    "context",
    "core",
    "fs",
    "llm",
    "plan",
    "preset",
    "sandbox",
    "sdk",
    "session",
    "shell",
    "skill",
    "subprocess",
    "terminal",
    "workspace",
)
_SOURCE_PATHS = (
    "LICENSE",
    "README.md",
    "THIRD_PARTY_NOTICES.md",
    "apps/cli",
    "python",
    *(f"packages/{name}" for name in _PACKAGES),
)
_SUFFIXES = {".cjs", ".js", ".json", ".md", ".mjs", ".py", ".ts", ".tsx", ".txt", ".yaml", ".yml"}
_EXCLUDED = {
    "__snapshots__",
    "__tests__",
    "dist",
    "fixtures",
    "node_modules",
    "snapshots",
    "test",
    "tests",
}
_MAX_FILES = 2500
_MAX_FILE_BYTES = 256 * 1024
_MAX_SOURCE_BYTES = 12 * 1024 * 1024
_MAX_ARCHIVE_BYTES = 16 * 1024 * 1024

# Preserve each release's canonical file mapping digest for already frozen runs.
_PROJECTION_SHA256 = {
    "ddac96760b6edf8fa0fe17cbdcf0b512f4c12b2c": "50b95cda4d8ed271544b493c479d92900014c1750ceb5c4db80255c590688085",
}


def _projection_digest(commit):
    if not isinstance(commit, str) or commit not in _PROJECTION_SHA256:
        raise ValueError("Unknown pinned DSH source projection commit")
    return _PROJECTION_SHA256[commit]


def normalize_reference_source(descriptor, *, base_dir):
    """Validate the archival source pointer before the run loads its bytes."""
    if not isinstance(descriptor, dict) or set(descriptor) != {"path", "sha256", "commit"}:
        raise ValueError("Expected a DSH source archive path, SHA-256 and release commit")
    path, digest = descriptor["path"], descriptor["sha256"]
    if not isinstance(path, str) or not path.strip() or "\0" in path:
        raise ValueError("Invalid DSH source archive path")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("Invalid DSH source archive SHA-256")
    _projection_digest(descriptor["commit"])
    path = Path(path)
    if not path.is_absolute():
        if base_dir is None:
            raise ValueError("Relative DSH source archive paths require a Recipe directory")
        path = Path(base_dir) / path
    return dict(descriptor, path=os.path.abspath(path))


def _included(path):
    name = PurePosixPath(path)
    return (
        any(path == prefix or path.startswith(prefix + "/") for prefix in _SOURCE_PATHS)
        and (name.name in {"LICENSE", "NOTICE", "COPYING", "COPYRIGHT"} or name.suffix in _SUFFIXES)
        and not _EXCLUDED.intersection(name.parts)
        and not any(marker in name.name for marker in (".spec.", ".test.", "_test.py"))
    )


def _checked_files(files, commit):
    if not isinstance(files, dict) or "LICENSE" not in files or len(files) > _MAX_FILES:
        raise ValueError("Invalid DSH source archive inventory")
    collected = {}
    total = 0
    for path, content in files.items():
        validate_project_path(path)
        if not isinstance(content, str) or "\0" in content:
            raise ValueError("Invalid file in DSH source archive")
        data = content.encode("utf-8")
        if len(data) > _MAX_FILE_BYTES:
            raise ValueError("DSH source file exceeds the archive limit")
        total += len(data)
        if total > _MAX_SOURCE_BYTES:
            raise ValueError("DSH source files exceed the archive limit")
        collected[path] = data
    if sha256(encode_json(files)).hexdigest() != _projection_digest(commit):
        raise ValueError("DSH source contents differ from the pinned release projection")
    return collected


def _read_payload(path):
    path = checked_path(path.parent, path.name)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags, 0o600), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Expected a regular DSH source archive")
        payload = stream.read(_MAX_ARCHIVE_BYTES + 1)
    if len(payload) > _MAX_ARCHIVE_BYTES:
        raise ValueError("DSH source archive exceeds its size limit")
    return payload


def _read_files(payload, commit):
    with gzip.GzipFile(fileobj=BytesIO(payload)) as stream:
        data = stream.read(_MAX_ARCHIVE_BYTES + 1)
    if len(data) > _MAX_ARCHIVE_BYTES:
        raise ValueError("Expanded DSH source archive exceeds its size limit")
    record = load_json_strict(data)
    if not isinstance(record, dict) or set(record) != {"commit", "files"} or record["commit"] != commit:
        raise ValueError("DSH source archive release identity is invalid")
    return _checked_files(record["files"], commit)


def read_reference_source(descriptor):
    """Read checked DSH text files from the archived release projection."""
    reference = normalize_reference_source(descriptor, base_dir=None)
    payload = _read_payload(Path(reference["path"]))
    if sha256(payload).hexdigest() != reference["sha256"]:
        raise ValueError("Frozen DSH source archive SHA-256 differs")
    return _read_files(payload, reference["commit"])


def _git(checkout, *args, data=None):
    result = run_binary(
        ["git", "--no-replace-objects", "-C", checkout, *args],
        env=dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="", GIT_NO_LAZY_FETCH="1"),
        timeout=30,
        data=data,
    )
    if result["timed_out"] or result["code"] != 0:
        raise ValueError("Unable to read the pinned DSH commit from the Git checkout")
    return result["stdout"]


def _inventory(checkout, commit):
    listing = _git(checkout, "ls-tree", "-r", "-l", "-z", commit, "--", *_SOURCE_PATHS)
    selected = []
    total = 0
    for row in listing.split(b"\0")[:-1]:
        header, name = row.split(b"\t", 1)
        mode, kind, oid, length = header.split()
        path = name.decode("utf-8")
        if not _included(path) or mode not in (b"100644", b"100755"):
            continue
        validate_project_path(path)
        size = int(length)
        if kind != b"blob" or size > _MAX_FILE_BYTES:
            raise ValueError("Invalid blob in the pinned DSH source tree")
        selected.append((path, oid, size))
        total += size
    if len(selected) > _MAX_FILES or total > _MAX_SOURCE_BYTES:
        raise ValueError("Pinned DSH source tree exceeds the archive limits")
    return selected


def _archive_checkout(checkout, commit):
    items = _inventory(checkout, commit)
    request = b"".join(oid + b"\n" for _, oid, _ in items)
    output = BytesIO(_git(checkout, "cat-file", "--batch", data=request))
    files = {}
    for path, oid, size in items:
        header = oid + b" blob " + str(size).encode("ascii") + b"\n"
        if output.readline(128) != header:
            raise ValueError("DSH Git blob header does not match its source inventory")
        data = output.read(size)
        blob = b"blob " + str(size).encode("ascii") + b"\0" + data
        if output.read(1) != b"\n" or sha1(blob, usedforsecurity=False).hexdigest().encode() != oid:
            raise ValueError("DSH Git blob does not match its source inventory")
        files[path] = data.decode("utf-8")
    if output.read(1):
        raise ValueError("Unexpected data in DSH Git source output")
    _checked_files(files, commit)
    content = encode_json(dict(commit=commit, files=files))
    if len(content) > _MAX_ARCHIVE_BYTES:
        raise ValueError("Expanded DSH source archive exceeds its size limit")
    payload = BytesIO()
    with gzip.GzipFile(fileobj=payload, mode="wb", mtime=0) as stream:
        stream.write(content)
    return payload.getvalue()


def _fetch_release(release, *, cancelled):
    with TemporaryDirectory(prefix="corsi-dsh-reference-") as checkout:
        run_supervised(["git", "-C", checkout, "init", "--bare", "--quiet"], cancelled=cancelled)
        run_supervised(
            [
                "git",
                "-C",
                checkout,
                "-c",
                "credential.interactive=false",
                "-c",
                "credential.helper=",
                "-c",
                "transfer.fsckObjects=true",
                "fetch",
                "--depth=1",
                "--no-tags",
                release["repository"],
                f"refs/tags/{release['tag']}",
            ],
            cancelled=cancelled,
            timeout=180,
        )
        commit = _git(checkout, "rev-parse", "FETCH_HEAD^{commit}").decode("ascii").strip()
        if commit != release["commit"]:
            raise ValueError("Published DSH source tag differs from the pinned runtime release")
        return _archive_checkout(checkout, commit)


def freeze_reference_source(destination, *, checkout=None, source_cache=None, offline=False, cancelled=lambda: False):
    """Publish the immutable reference into the Experiment output and return its identity."""
    destination = Path(destination).absolute()
    release = release_identity()
    commit = release["commit"]
    _projection_digest(commit)
    cached = Path(source_cache) / f"dsh-source-{commit}.json.gz" if source_cache else None
    if cancelled():
        raise InterruptedError("DSH source reference preparation cancelled")
    if destination.exists() or destination.is_symlink():
        payload = _read_payload(destination)
        _read_files(payload, commit)
        return dict(path=str(destination), sha256=sha256(payload).hexdigest(), commit=commit)

    if checkout is not None:
        payload = _archive_checkout(Path(checkout).absolute(), commit)
    elif cached is not None and (cached.exists() or cached.is_symlink()):
        payload = _read_payload(cached)
        _read_files(payload, commit)
    elif offline:
        raise ValueError("Offline DSH source reference requires a pinned Git checkout or source cache")
    else:
        payload = _fetch_release(release, cancelled=cancelled)
        if cached is not None:
            ensure_directory(cached.parent)
            durable_publish(cached, payload)
    if cancelled():
        raise InterruptedError("DSH source reference preparation cancelled")
    ensure_directory(destination.parent)
    durable_publish(destination, payload)
    return dict(path=str(destination), sha256=sha256(payload).hexdigest(), commit=commit)
