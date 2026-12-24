# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Optimistic-lock (expected_sha256 CAS) read/write helpers for unfrozen recipe.yaml."""

from __future__ import annotations

import hashlib
import os
import tempfile
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from filelock import FileLock

from corsi.application.recipe.composition import read_document
from corsi.application.recipe.loader import load_config
from corsi.substrate.yaml_config import load_configuration


class RecipeHashConflictError(ValueError):
    """Raised when an expected_sha256 CAS check does not match the current file on disk."""

    def __init__(self, path: Path, expected_sha256: str, current_sha256: str) -> None:
        super().__init__(
            f"Recipe hash conflict for {path.name}: expected {expected_sha256[:12]}, current {current_sha256[:12]}"
        )
        self.path = path
        self.expected_sha256 = expected_sha256
        self.current_sha256 = current_sha256


@dataclass(frozen=True)
class EditableRecipeSnapshot:
    """Point-in-time snapshot of an unfrozen recipe YAML file."""

    path: Path
    content: str
    sha256: str


def compute_recipe_sha256(raw: bytes | str) -> str:
    """Compute the canonical SHA-256 hex digest for recipe YAML bytes or UTF-8 text."""
    data = raw.encode("utf-8") if isinstance(raw, str) else raw
    return hashlib.sha256(data).hexdigest()


def _deep_merge_patch(base: Mapping[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = deepcopy(dict(base))
    for key, value in patch.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = _deep_merge_patch(merged[key], value)
        else:
            merged[key] = deepcopy(value)
    return merged


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    mode: int | None = None
    if target.exists():
        mode = target.stat().st_mode & 0o777
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(tmp_name, mode)
        os.replace(tmp_name, target)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def read_editable_recipe(path: str | Path) -> EditableRecipeSnapshot:
    """Read an unfrozen recipe YAML file together with its current SHA-256 digest."""
    resolved = Path(path).resolve(strict=True)
    raw = resolved.read_bytes()
    return EditableRecipeSnapshot(
        path=resolved,
        content=raw.decode("utf-8"),
        sha256=compute_recipe_sha256(raw),
    )


def verify_confirmed_recipe_hash(path: str | Path, confirmed_sha256: str) -> EditableRecipeSnapshot:
    """Verify the current recipe file matches the SHA-256 previously confirmed by the user."""
    snapshot = read_editable_recipe(path)
    if snapshot.sha256 != confirmed_sha256:
        raise RecipeHashConflictError(snapshot.path, confirmed_sha256, snapshot.sha256)
    return snapshot


def update_editable_recipe(
    path: str | Path,
    *,
    expected_sha256: str,
    content: str | None = None,
    patch: Mapping[str, Any] | None = None,
    validate: bool = True,
) -> EditableRecipeSnapshot:
    """Conditionally update an unfrozen recipe YAML file under a FileLock CAS check."""
    if (content is None) == (patch is None):
        raise ValueError("Provide exactly one of 'content' or 'patch'")
    resolved = Path(path).resolve(strict=True)
    lock_path = str(resolved) + ".lock"
    with FileLock(lock_path, timeout=10.0):
        current_bytes = resolved.read_bytes()
        current_sha = compute_recipe_sha256(current_bytes)
        if current_sha != expected_sha256:
            raise RecipeHashConflictError(resolved, expected_sha256, current_sha)
        if content is not None:
            new_bytes = content.encode("utf-8")
        else:
            parsed = load_configuration(current_bytes)
            if not isinstance(parsed, Mapping):
                raise ValueError("Current recipe YAML must be a mapping to apply a patch")
            merged = _deep_merge_patch(parsed, patch or {})
            new_text = yaml.safe_dump(merged, sort_keys=False, allow_unicode=True)
            new_bytes = new_text.encode("utf-8")
        # Always enforce valid YAML mapping syntax and literal-secret rejection before writing.
        read_document(resolved, content=new_bytes)
        if validate:
            load_config(resolved, content=new_bytes, components=False)
        _atomic_write_bytes(resolved, new_bytes)
        return EditableRecipeSnapshot(
            path=resolved,
            content=new_bytes.decode("utf-8"),
            sha256=compute_recipe_sha256(new_bytes),
        )
