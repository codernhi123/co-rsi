# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Select Harbor tasks at preparation and freeze each complete private task tree."""

from __future__ import annotations

import asyncio
import io
import random
import re
import tarfile
from pathlib import Path
from typing import TypeVar
from urllib.parse import urlsplit

from corsi.substrate.sandbox.payload import MAX_INLINE_BYTES, MAX_INLINE_FILES, relative_path, safe_extract_tar

_T = TypeVar("_T")
_DATASET_SEGMENT = r"[A-Za-z0-9][A-Za-z0-9_.-]*"
_DATASET_REF_RE = re.compile(rf"^{_DATASET_SEGMENT}(?:/{_DATASET_SEGMENT})?@{_DATASET_SEGMENT}$")


def validate_dataset_ref(dataset: str) -> str:
    """Validate a public Harbor registry reference (name@version or org/name@version)."""
    if not isinstance(dataset, str) or not _DATASET_REF_RE.fullmatch(dataset):
        raise ValueError("Expected a Harbor registry reference of the form name@version or org/name@version")
    return dataset


def validate_registry_url(registry_url: str) -> str:
    """Validate an HTTPS Harbor registry URL without embedded credentials, query, or fragment."""
    if not isinstance(registry_url, str) or not registry_url.strip():
        raise ValueError("Expected an HTTPS Harbor registry URL")
    parsed = urlsplit(registry_url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("Expected an HTTPS Harbor registry URL")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Harbor registry URL cannot include credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("Harbor registry URL cannot include a query or fragment")
    return registry_url


def _select(
    items: list[tuple[str, _T]], names: list[str], limit: int | None, seed: int | None = None
) -> list[_T]:
    by_name = dict(items)
    if len(by_name) != len(items) or len(set(names)) != len(names):
        raise ValueError("Duplicate Harbor task name")
    missing = set(names).difference(by_name)
    if missing:
        raise ValueError(f"Unknown Harbor tasks: {sorted(missing)}")
    if names:
        candidates = list(names)
    else:
        candidates = sorted(by_name)
        if seed is not None:
            if type(seed) is not int:
                raise ValueError("Harbor seed must be an integer")
            random.Random(seed).shuffle(candidates)
    selected = candidates[:limit]
    if not selected:
        raise ValueError("Empty Harbor task selection")
    result: list[_T] = []
    for name in selected:
        value = by_name.get(name)
        if value is None:
            raise ValueError(f"Unknown Harbor task: {name!r}")
        result.append(value)
    return result


async def _download(
    dataset: str,
    names: list[str],
    limit: int | None,
    seed: int | None = None,
    registry_url: str | None = None,
) -> list[Path]:
    from harbor.models.task.id import GitTaskId
    from harbor.registry.client.factory import RegistryClientFactory
    from harbor.tasks.client import TaskClient

    if registry_url is not None:
        validate_registry_url(registry_url)
        client = RegistryClientFactory.create(registry_url=registry_url)
    else:
        client = RegistryClientFactory.create()
    metadata = await client.get_dataset_metadata(dataset)
    ids = _select([(task.get_name(), task) for task in metadata.task_ids], names, limit, seed=seed)
    if any(not isinstance(task, GitTaskId) or not task.git_url.startswith("https://") for task in ids):
        raise ValueError("Only HTTPS Git tasks are supported in the public Harbor registry")
    return (await TaskClient().download_tasks(ids)).paths


def resolve_tasks(
    dataset: str,
    *,
    limit: int | None,
    names: list[str],
    seed: int | None = None,
    registry_url: str | None = None,
) -> list[Path]:
    """Resolve Harbor task directories from an absolute local path or a versioned registry ref."""
    if registry_url is not None:
        validate_registry_url(registry_url)
    root = Path(dataset)
    if root.is_absolute():
        if not root.is_dir() or root.is_symlink():
            raise ValueError(f"Expected a local Harbor directory: {root}")
        paths = [root] if (root / "task.toml").is_file() else sorted(root.iterdir())
        return _select([(p.name, p) for p in paths if (p / "task.toml").is_file()], names, limit, seed=seed)
    validate_dataset_ref(dataset)
    return asyncio.run(_download(dataset, names, limit, seed=seed, registry_url=registry_url))


def pack_task(path: Path) -> bytes:
    """Pack a Harbor task directory deterministically, preserving executable bits without host metadata."""
    if path.is_symlink() or not (path / "task.toml").is_file():
        raise ValueError(f"Expected a Harbor task directory: {path}")
    stream = io.BytesIO()
    size = 0
    with tarfile.open(fileobj=stream, mode="w") as archive:
        for i, entry in enumerate(sorted(path.rglob("*"))):
            if i >= MAX_INLINE_FILES:
                raise ValueError("Harbor task exceeds the sandbox entry limit")
            if entry.is_symlink() or not (entry.is_dir() or entry.is_file()):
                raise ValueError(f"Unsupported Harbor task entry: {entry}")
            member = tarfile.TarInfo(relative_path(entry.relative_to(path).as_posix()))
            if entry.is_dir():
                member.type = tarfile.DIRTYPE
                member.mode = 0o755
                archive.addfile(member)
            else:
                stat = entry.stat()
                size += stat.st_size
                if size > MAX_INLINE_BYTES:
                    raise ValueError("Harbor task exceeds the sandbox byte limit")
                member.mode = 0o755 if stat.st_mode & 0o111 else 0o644
                member.size = stat.st_size
                with entry.open("rb") as source:
                    archive.addfile(member, source)
    return stream.getvalue()


def unpack_task(data: bytes, destination: Path) -> None:
    """Restore a packed Harbor task tar archive into a fresh empty directory."""
    destination.mkdir(parents=True, exist_ok=True)
    if destination.is_symlink() or any(destination.iterdir()):
        raise ValueError("Harbor task destination must be an empty directory")
    safe_extract_tar(data, destination)
    if not (destination / "task.toml").is_file():
        raise ValueError("Missing task.toml in Harbor snapshot")
