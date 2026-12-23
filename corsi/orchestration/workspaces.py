# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Frozen public reference views and explicitly published branch contributions."""

import base64
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
from pathlib import Path, PurePosixPath

from corsi.substrate.configuration import ConfigurationError, fields, integer


def safe_path(name):
    if not isinstance(name, str) or not name:
        raise ValueError("Expected a safe relative shared file path")
    invalid = any(token in name for token in ("\\", ":")) or not name.isprintable()
    if invalid or PurePosixPath(name).is_absolute() or any(p in ("", ".", "..") for p in name.split("/")):
        raise ValueError("Expected a safe relative shared file path")
    return name


def validate_files(files, *, max_bytes, max_files):
    if not isinstance(files, dict) or len(files) > max_files:
        raise ValueError("Shared file count exceeds the limit")
    total = 0
    result = {}
    for name, value in sorted(files.items()):
        safe_path(name)
        if not isinstance(value, str) or len(value) > (max_bytes * 4 // 3 + 8):
            raise ValueError("Invalid shared file encoding or size")
        data = base64.b64decode(value, validate=True)
        total += len(data)
        if total > max_bytes:
            raise ValueError("Shared file bytes exceed the limit")
        result[name] = base64.b64encode(data).decode("ascii")
    names = set(result)
    if any(str(parent) in names for name in names for parent in PurePosixPath(name).parents):
        raise ValueError("Shared files conflict with a directory")
    return result


def collect_files(directory, *, max_bytes, max_files):
    root = Path(directory)
    files, total = {}, 0
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(path, "is_junction", lambda: False)():
            raise ValueError("Shared files cannot contain symbolic links")
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Shared files must be regular unlinked files")
        if len(files) >= max_files or total + info.st_size > max_bytes:
            raise ValueError("Shared contribution exceeds limits")
        from corsi.substrate.storage._archive_storage import open_regular

        name = path.relative_to(root).as_posix()
        with open_regular(root, safe_path(name)) as stream:
            if os.fstat(stream.fileno()).st_nlink != 1:
                raise ValueError("Shared files cannot be hard links")
            data = stream.read(max_bytes - total + 1)
        total += len(data)
        if total > max_bytes:
            raise ValueError("Shared contribution exceeds limits")
        files[name] = base64.b64encode(data).decode("ascii")
    return validate_files(files, max_bytes=max_bytes, max_files=max_files)


def normalize_workspace(config, *, base_dir=None, frozen=False):
    value = fields(config, dict(references={}, contributions=False, max_bytes=2097152, max_files=128))
    integer(value["max_bytes"], "execution.workspace.max_bytes", 1)
    integer(value["max_files"], "execution.workspace.max_files", 1)
    if value["max_bytes"] > 33554432 or value["max_files"] > 1024:
        raise ConfigurationError("execution.workspace", "Maximum 32 MiB and 1024 files per publication")
    if not isinstance(value["contributions"], bool) or not isinstance(value["references"], dict):
        raise ConfigurationError("execution.workspace", "Expected boolean contributions and reference mapping")
    references = {}
    for name, source in value["references"].items():
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            raise ConfigurationError("execution.workspace.references", "Invalid reference name")
        try:
            if isinstance(source, dict):
                files = validate_files(source, max_bytes=value["max_bytes"], max_files=value["max_files"])
            else:
                if frozen:
                    raise ValueError("Frozen references require embedded file bytes")
                path = Path(source)
                if not path.is_absolute():
                    path = Path(base_dir or Path.cwd()) / path
                linked = path.is_symlink() or getattr(path, "is_junction", lambda: False)()
                if linked or not path.is_dir():
                    raise ValueError("Reference must be an existing directory without links")
                files = collect_files(path, max_bytes=value["max_bytes"], max_files=value["max_files"])
            references[name] = files
        except (OSError, ValueError, TypeError) as exc:
            raise ConfigurationError("execution.workspace.references." + name, str(exc)) from None
    value["references"] = references
    return value


def materialize(run_id, attempt, stage, policy, contributions):
    """Publish a content-addressed view; a running call never observes later writes."""
    files = {
        f"references/{group}/{name}": data
        for group, group_files in policy["references"].items()
        for name, data in group_files.items()
    }
    for source, source_files in contributions.items():
        safe_path(source)
        files.update({f"contributions/{source}/{name}": data for name, data in source_files.items()})
    # Full notes remain available on disk. Only a small fact index is the default
    # reading entry; no model, task-specific parser or Agent-authored report is required.
    index_rows = []
    for source, source_files in reversed(list(contributions.items())):
        encoded = source_files.get("platform-experience.json")
        if encoded is None:
            continue
        try:
            note = json.loads(base64.b64decode(encoded, validate=True))
            row = dict(
                source=source,
                details=f"contributions/{source}/platform-experience.json",
                changed_paths=note.get("changed_paths", [])[:6],
                termination=note.get("termination"),
                trial_count=note.get("trial_count"),
                recent=[
                    dict(
                        kind=r.get("kind"),
                        purpose=str(r.get("purpose", ""))[:160],
                        status=r.get("status"),
                        facts=r.get("facts", {}),
                    )
                    for r in note.get("records", [])[-2:]
                ],
            )
        except (ValueError, TypeError, AttributeError):
            continue
        if len(index_rows) == 20 or len(json.dumps(index_rows + [row]).encode()) > 16000:
            break
        index_rows.append(row)
    if index_rows:
        index = dict(
            schema_version=1,
            records=index_rows,
            instruction="Read relevant entries only, then follow their detail paths. "
            "Results apply to recorded source and regime; a timeout is not a disproved direction.",
            truncated=len(index_rows) < len(contributions),
        )
        files["EXPERIENCE_INDEX.json"] = base64.b64encode(json.dumps(index).encode()).decode()
    identity = json.dumps([run_id, attempt, stage, files], sort_keys=True).encode()
    digest = hashlib.sha256(identity).hexdigest()
    root = Path(tempfile.gettempdir()) / ("corsi-shared-" + hashlib.sha256(run_id.encode()).hexdigest()[:16])
    root.mkdir(mode=0o755, exist_ok=True)
    info = root.lstat()
    unsafe = os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o022)
    if not stat.S_ISDIR(info.st_mode) or unsafe:
        raise ValueError("Unsafe shared workspace root")
    root.chmod(0o755)
    destination = root / digest[:32]
    if destination.exists() or destination.is_symlink():
        if destination.is_symlink() or not destination.is_dir():
            raise ValueError("Invalid shared workspace view")
        actual = collect_files(destination, max_bytes=sum(len(v) for v in files.values()) + 1, max_files=len(files) + 1)
        if actual != files:
            raise ValueError("Shared workspace view changed")
    else:
        temporary = Path(tempfile.mkdtemp(dir=root, prefix=".view-"))
        try:
            for name, data in files.items():
                path = temporary / safe_path(name)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(base64.b64decode(data, validate=True))
                if os.name == "posix":
                    path.chmod(0o444)
            for directory in sorted((p for p in temporary.rglob("*") if p.is_dir()), reverse=True):
                directory.chmod(0o755)
            temporary.chmod(0o755)
            temporary.replace(destination)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)
    return dict(
        path=str(destination),
        view_id=digest,
        contributions=policy["contributions"],
        max_bytes=policy["max_bytes"],
        max_files=policy["max_files"],
        publication_artifact="workspace-contribution",
        instruction=(
            "Read EXPERIENCE_INDEX.json first when present; follow only relevant detail links. "
            "Do not read every publication. "
            if index_rows
            else ""
        )
        + "Read-only frozen view. Explicitly import adopted files into your candidate; "
        "shared files are not candidate code and grant no parent eligibility.",
    )


def frozen_contributions(run_id, view_id, manifest):
    """Restore publication order lost by canonical JSON object serialization.

    New manifests carry an explicit ordered list. Legacy views can recover that
    order only from their already frozen, content-hash-verified index. The caller
    must still regenerate the descriptor and compare it with the frozen input.
    """
    sources = manifest["contributions"]
    order = manifest.get("contribution_order")
    if order is not None:
        if (
            not isinstance(order, list)
            or len(order) != len(sources)
            or any(not isinstance(s, str) for s in order)
        ):
            raise ValueError("Invalid frozen contribution order")
        if set(order) != set(sources):
            raise ValueError("Invalid frozen contribution order")
        return {s: sources[s] for s in order}
    if not re.fullmatch(r"[0-9a-f]{64}", view_id):
        raise ValueError("Invalid frozen shared view identity")
    root = Path(tempfile.gettempdir()) / ("corsi-shared-" + hashlib.sha256(run_id.encode()).hexdigest()[:16])
    path = root / view_id[:32]
    if not path.exists():
        return sources  # Regeneration below must still match the original ID.
    if root.is_symlink() or path.is_symlink():
        raise ValueError("Invalid frozen shared view path")
    expected = {
        f"references/{group}/{name}": data
        for group, files in manifest["policy"]["references"].items()
        for name, data in files.items()
    }
    expected.update(
        {f"contributions/{source}/{name}": data for source, files in sources.items() for name, data in files.items()}
    )
    size = sum(len(base64.b64decode(v, validate=True)) for v in expected.values())
    actual = collect_files(path, max_bytes=size + 32768, max_files=len(expected) + 1)
    identity = hashlib.sha256(
        json.dumps([run_id, manifest["attempt"], manifest["stage"], actual], sort_keys=True).encode()
    ).hexdigest()
    if identity != view_id or {k: v for k, v in actual.items() if k != "EXPERIENCE_INDEX.json"} != expected:
        raise ValueError("Frozen shared view content does not match its manifest")
    index = actual.get("EXPERIENCE_INDEX.json")
    if index is None:
        return sources
    rows = json.loads(base64.b64decode(index, validate=True))["records"]
    recent = [row["source"] for row in rows]
    if len(set(recent)) != len(recent) or set(recent) - set(sources):
        raise ValueError("Invalid frozen experience index order")
    # Index rows are newest first. Unindexed older publications do not affect
    # the bounded index; the final descriptor comparison remains mandatory.
    order = sorted(set(sources) - set(recent)) + list(reversed(recent))
    return {s: sources[s] for s in order}
