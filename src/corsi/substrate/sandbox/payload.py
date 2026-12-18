# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bounded regular-file transport and archive sanitization shared by sandbox clients, backends, and the Broker."""

from __future__ import annotations

import base64
import hashlib
import io
import os
import tarfile
from bisect import bisect_left
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath

TRANSPORT = "corsi-stream-settlement-v1"
TASK_DIRECTORY = "/tmp/task"
TASK_REQUEST_NAME = "corsi-task-request.json"
TASK_REQUEST_PATH = f"{TASK_DIRECTORY}/{TASK_REQUEST_NAME}"
MAX_INLINE_BYTES = 16 * 1024 * 1024
MAX_INLINE_FILES = 4096
MAX_INLINE_WIRE_BYTES = 32 * 1024 * 1024
MAX_CONTROL_RESPONSE_BYTES = 64 * 1024 * 1024
# Allow the root directory and a directory for every permitted file.
MAX_ARCHIVE_ENTRIES = 2 * MAX_INLINE_FILES + 1
ARTIFACT_CHUNK = 1024 * 1024
MAX_EXECUTION_ARTIFACT_PATHS = 8
ARTIFACT_LIMIT_CAPABILITY = "artifact_size_limit_v1"
HISTORY_REQUEST_BYTES = 16 * 1024
HISTORY_RESPONSE_BYTES = 128 * 1024
SETTLEMENT_SECONDS = 30
SETTLEMENT_CLIENT_GRACE_SECONDS = 2


def relative_path(value):
    error = "Sandbox paths must be canonical relative paths"
    if not isinstance(value, str) or not value:
        raise ValueError(error)
    if any(char in value for char in ("\\", ":", "\x00")):
        raise ValueError(error)
    if any(part in ("", ".", "..") for part in value.split("/")) or PurePosixPath(value).is_absolute():
        raise ValueError(error)
    return value


def _validate_file_tree(entries, files):
    ordered = sorted(entries)
    for name in files:
        descendants = name + "/"
        position = bisect_left(ordered, descendants)
        if position < len(ordered) and ordered[position].startswith(descendants):
            raise ValueError("Sandbox contains overlapping files because a file path cannot contain descendants")


def decode_files(files):
    if not isinstance(files, dict) or len(files) > MAX_INLINE_FILES:
        raise ValueError("Invalid sandbox file manifest")
    result, total = {}, 0
    for name, encoded in files.items():
        relative_path(name)
        if not isinstance(encoded, str) or len(encoded) > MAX_INLINE_WIRE_BYTES:
            raise ValueError("Invalid sandbox file encoding")
        data = base64.b64decode(encoded, validate=True)
        total += len(data)
        if total > MAX_INLINE_BYTES:
            raise ValueError("Sandbox file payload exceeds limit")
        result[name] = data
    _validate_file_tree(result, result)
    return result


def _archive_root(name):
    if "/" in relative_path(name):
        raise ValueError("Sandbox archive root must be one path component")


def pack_files(files, *, directory_name="task"):
    contents = decode_files(files)
    _archive_root(directory_name)
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        directory = tarfile.TarInfo(directory_name)
        directory.type, directory.mode = tarfile.DIRTYPE, 0o700
        archive.addfile(directory)
        for name, data in contents.items():
            info = tarfile.TarInfo(directory_name + "/" + name)
            info.size, info.mode = len(data), 0o600
            archive.addfile(info, io.BytesIO(data))
    return stream.getvalue()


def unpack_files(raw, prefix):
    """Read without extracting to the host; reject links, devices and duplicates."""
    _archive_root(prefix)
    if len(raw) > MAX_INLINE_WIRE_BYTES:
        raise ValueError("Sandbox result archive exceeds limit")
    result, total = {}, 0
    entries = set()
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
        for index, member in enumerate(archive):
            if index >= MAX_ARCHIVE_ENTRIES:
                raise ValueError("Too many sandbox archive entries")
            is_directory = member.isdir()
            name = relative_path(member.name.rstrip("/") if is_directory else member.name)
            if name != prefix and not name.startswith(prefix + "/"):
                raise ValueError("Sandbox archive escaped its result path")
            if name in entries:
                raise ValueError("Duplicate sandbox result path")
            entries.add(name)
            if is_directory:
                continue
            if not member.isfile() or member.size < 0:
                raise ValueError("Sandbox results must be regular files")
            if len(result) >= MAX_INLINE_FILES:
                raise ValueError("Too many sandbox result files")
            total += member.size
            if total > MAX_INLINE_BYTES:
                raise ValueError("Sandbox results exceed limit")
            stream = archive.extractfile(member)
            data = stream.read(member.size + 1)
            if len(data) != member.size:
                raise ValueError("Incomplete sandbox result file")
            result[name] = base64.b64encode(data).decode("ascii")
    _validate_file_tree(entries, result)
    return result


def stdout_bytes(raw):
    """Decode bounded Docker non-TTY frames without trusting frame lengths."""
    import struct

    if len(raw) > MAX_INLINE_WIRE_BYTES:
        raise ValueError("Sandbox logs exceed limit")
    output, offset = bytearray(), 0
    while offset < len(raw):
        header_end = offset + 8
        if header_end > len(raw):
            raise ValueError("Incomplete Docker log frame")
        channel, size = struct.unpack_from(">B3xI", raw, offset)
        payload_end = header_end + size
        if payload_end > len(raw):
            raise ValueError("Incomplete Docker log payload")
        if channel == 1:
            output.extend(raw[header_end:payload_end])
        offset = payload_end
    return bytes(output)


def audit_from_logs(raw, *, require_latest=False):
    import json

    latest = None
    lines = stdout_bytes(raw).splitlines()
    for line in lines[-1:] if require_latest else lines:
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict) and isinstance(value.get("corsi_gateway_audit"), dict):
            latest = value["corsi_gateway_audit"]
    if latest is None:
        raise ValueError("Gateway audit is unavailable")
    return {"corsi-gateway-audit.json": base64.b64encode(json.dumps(latest).encode()).decode()}


def _canonical_tar_path(raw_name: str, *, is_dir: bool) -> str:
    trimmed = raw_name[:-1] if is_dir and raw_name.endswith("/") else raw_name
    if trimmed.startswith("./") and len(trimmed) > 2:
        trimmed = trimmed[2:]
    if not trimmed or PurePosixPath(trimmed).is_absolute():
        raise ValueError(f"Unsafe copy-out path: {raw_name!r}")
    if any(ch in trimmed for ch in ("\\", ":", "\x00")):
        raise ValueError(f"Unsafe copy-out characters: {raw_name!r}")
    parts = trimmed.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Unsafe copy-out traversal segment: {raw_name!r}")
    return trimmed


def _is_nested_git(path: str) -> bool:
    parts = path.split("/")
    return ".git" in parts or ".gitmodules" in parts


def _matches_prefix(path: str, prefixes: tuple[str, ...]) -> bool:
    return any(path == prefix or path.startswith(f"{prefix}/") for prefix in prefixes)


def _unsafe_member_reason(
    member: tarfile.TarInfo,
    *,
    allow_nested_git: bool,
    prefixes: tuple[str, ...] | None,
) -> tuple[str | None, str | None]:
    if member.issym() or member.islnk():
        return member.name, "link_forbidden"
    if member.isdev() or member.isfifo():
        return member.name, "special_file_forbidden"
    if not member.isdir() and (not member.isfile() or member.size < 0):
        return member.name, "non_regular_entry"
    try:
        clean_path = _canonical_tar_path(member.name, is_dir=member.isdir())
    except ValueError:
        return member.name, "path_escape"
    if not allow_nested_git and _is_nested_git(clean_path):
        return clean_path, "nested_git_forbidden"
    if prefixes is not None and not _matches_prefix(clean_path, prefixes):
        return clean_path, "outside_allowed_prefix"
    return clean_path, None


def sanitize_copy_out_tar(
    raw: bytes,
    *,
    allowed_prefixes: Sequence[str] | None = None,
    allow_nested_git: bool = False,
    collect_rejected: bool = False,
    max_bytes: int = MAX_INLINE_BYTES,
    max_files: int = MAX_INLINE_FILES,
) -> tuple[bytes, dict]:
    """Sanitize a sandbox copy-out tar stream: reject escapes/links/nested .git and strip SUID/SGID."""
    if len(raw) > max_bytes * 2:
        raise ValueError("Copy-out tar archive exceeds raw size limit")

    prefixes: tuple[str, ...] | None = None
    if allowed_prefixes is not None:
        prefixes = tuple(_canonical_tar_path(p, is_dir=True) for p in allowed_prefixes)

    clean_stream = io.BytesIO()
    file_records: list[dict[str, object]] = []
    rejected_records: list[dict[str, str]] = []
    seen_files: set[str] = set()
    total_bytes = 0

    with (
        tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as src,
        tarfile.open(fileobj=clean_stream, mode="w") as dst,
    ):
        for idx, member in enumerate(src):
            if idx >= max_files:
                raise ValueError("Too many entries in copy-out archive")
            clean_path, reason = _unsafe_member_reason(
                member,
                allow_nested_git=allow_nested_git,
                prefixes=prefixes,
            )
            if reason is not None:
                if not collect_rejected:
                    raise ValueError(f"Rejected unsafe copy-out entry {clean_path!r}: {reason}")
                rejected_records.append({"path": str(clean_path), "reason": reason})
                continue
            if clean_path is None:
                raise ValueError("Unexpected empty copy-out path")
            if member.isdir():
                dir_info = tarfile.TarInfo(clean_path)
                dir_info.type = tarfile.DIRTYPE
                dir_info.mode = (member.mode or 0o755) & 0o777
                dst.addfile(dir_info)
                continue
            if clean_path in seen_files:
                raise ValueError(f"Duplicate copy-out path: {clean_path!r}")
            total_bytes += member.size
            if total_bytes > max_bytes:
                raise ValueError("Copy-out extracted content exceeds byte limit")
            extracted = src.extractfile(member)
            if extracted is None:
                raise ValueError(f"Missing content for regular tar entry: {clean_path!r}")
            data = extracted.read(member.size + 1)
            if len(data) != member.size:
                raise ValueError(f"Incomplete tar entry content: {clean_path!r}")
            seen_files.add(clean_path)
            clean_mode = (member.mode or 0o644) & ~0o6000 & 0o7777
            out_info = tarfile.TarInfo(clean_path)
            out_info.size = len(data)
            out_info.mode = clean_mode
            dst.addfile(out_info, io.BytesIO(data))
            file_records.append(
                {
                    "path": clean_path,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "size_bytes": len(data),
                    "mode": clean_mode,
                }
            )

    return clean_stream.getvalue(), {"files": file_records, "rejected": rejected_records}


def pack_relative_tar(files: Mapping[str, bytes]) -> bytes:
    """Pack a relative-path -> bytes mapping into a tar stream without a root wrapper directory."""
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        for name, data in files.items():
            relative_path(name)
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o600
            archive.addfile(info, io.BytesIO(data))
    return stream.getvalue()


def extract_tar_to_bytes_map(raw: bytes) -> dict[str, bytes]:
    """Extract regular file entries from a tar stream into a {name: bytes} mapping."""
    if not raw:
        return {}
    files: dict[str, bytes] = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as archive:
        for member in archive:
            if not member.isfile():
                continue
            extracted = archive.extractfile(member)
            if extracted is not None:
                files[member.name] = extracted.read()
    return files


def pack_directory_paths(root: Path, paths: Sequence[str]) -> bytes:
    """Pack selected relative paths inside root into a tar stream, rejecting symlinks and escapes."""
    if not paths:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w"):
            pass
        return buf.getvalue()
    root_resolved = root.resolve()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as archive:
        for raw_path in paths:
            rel = raw_path.lstrip("/")
            if not rel:
                raise ValueError(f"Invalid copy_out path: {raw_path!r}")
            candidate = root / rel
            if candidate.is_symlink():
                raise ValueError(f"Symlink copy_out rejected: {raw_path!r}")
            resolved = candidate.resolve()
            if resolved != root_resolved and not resolved.is_relative_to(root_resolved):
                raise ValueError(f"copy_out path escapes workspace: {raw_path!r}")
            if not candidate.exists():
                raise FileNotFoundError(f"copy_out path does not exist: {raw_path!r}")
            if candidate.is_dir():
                for walk_root, _, filenames in os.walk(candidate, followlinks=False):
                    walk_path = Path(walk_root)
                    for fname in sorted(filenames):
                        fpath = walk_path / fname
                        if fpath.is_symlink():
                            raise ValueError(f"Symlink copy_out rejected: {fpath}")
                        archive.add(fpath, arcname=fpath.relative_to(root).as_posix(), recursive=False)
            else:
                archive.add(candidate, arcname=candidate.relative_to(root).as_posix(), recursive=False)
    return buf.getvalue()


def safe_extract_tar(raw: bytes, target_root: Path, *, allow_nested_git: bool = True) -> None:
    """Sanitize a tar stream and extract regular files and directories safely under target_root."""
    sanitized, _ = sanitize_copy_out_tar(raw, allow_nested_git=allow_nested_git)
    target_root_resolved = target_root.resolve()
    with tarfile.open(fileobj=io.BytesIO(sanitized), mode="r:*") as archive:
        for member in archive:
            dest = (target_root_resolved / member.name).resolve()
            if dest != target_root_resolved and not dest.is_relative_to(target_root_resolved):
                raise ValueError(f"Archive path escapes workspace: {member.name!r}")
            if member.isdir():
                dest.mkdir(parents=True, exist_ok=True)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            extracted = archive.extractfile(member)
            if extracted is None:
                continue
            dest.write_bytes(extracted.read())
            if member.mode & 0o111:
                dest.chmod(0o755)
