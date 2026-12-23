# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""RSI harness asset taxonomy and guardrail tree immutability checks."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from enum import StrEnum
from pathlib import Path

from corsi.substrate.storage.scope_guard import _compile


class HarnessAssetClass(StrEnum):
    """Eight-part taxonomy of agent harness assets, separating mutable from immutable guardrails."""

    PROMPTS = "PROMPTS"
    SKILLS = "SKILLS"
    TOOLS = "TOOLS"
    MEMORY = "MEMORY"
    ROUTING = "ROUTING"
    WORKFLOWS = "WORKFLOWS"
    CONFIGS = "CONFIGS"
    GUARDRAILS = "GUARDRAILS"


def is_immutable(asset_class: HarnessAssetClass | str) -> bool:
    """Return True only for GUARDRAILS, which must never be modified by self-improvement."""
    resolved = asset_class if isinstance(asset_class, HarnessAssetClass) else HarnessAssetClass(asset_class)
    return resolved == HarnessAssetClass.GUARDRAILS


def snapshot_directory_tree(root: Path) -> dict[str, str]:
    """Hash all regular files under root into a mapping of relative POSIX path -> SHA-256."""
    if not root.exists():
        return {}
    if not root.is_dir():
        raise ValueError(f"Snapshot root must be a directory: {root}")
    resolved_root = root.resolve()
    hashes: dict[str, str] = {}
    for path in sorted(resolved_root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        rel_path = path.relative_to(resolved_root).as_posix()
        hashes[rel_path] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def verify_guardrail_tree_diff(
    before: Mapping[str, str],
    after: Mapping[str, str],
    guardrail_globs: Sequence[str] = ("guardrails/**", "SECURITY.md"),
) -> list[str]:
    """Return sorted guardrail paths added, deleted, or modified between two tree snapshots."""
    compiled = [_compile(glob.strip().removeprefix("./")) for glob in guardrail_globs]
    all_paths = set(before.keys()) | set(after.keys())
    tampered: list[str] = []
    for path in all_paths:
        if before.get(path) == after.get(path):
            continue
        if any(pattern.fullmatch(path) is not None for pattern in compiled):
            tampered.append(path)
    return sorted(tampered)
