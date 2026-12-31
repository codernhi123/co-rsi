# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""User-level ~/.corsi home directory and project workspace registry."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from filelock import FileLock

from corsi.substrate.storage._archive_storage import durable_publish, encode_json
from corsi.substrate.storage.run_registry import corsi_home_dir

DEFAULT_WORKSPACE_ID = "default"
_REGISTRY_SCHEMA_VERSION = 1


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _check_registry_path(path: Path) -> None:
    if path.is_symlink():
        raise ValueError("Workspace registry cannot be a symbolic link")


def _check_lock_path(path: Path) -> Path:
    lock_path = Path(str(path) + ".lock")
    if lock_path.is_symlink():
        raise ValueError("无效的锁文件")
    return lock_path


def _write_registry(path: Path, workspaces: list[dict[str, Any]]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_registry_path(path)
    payload: dict[str, Any] = {}
    if path.is_file():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = {}
        if isinstance(existing, dict):
            payload = dict(existing)
    # Remove legacy "projects" key once migrated into the unified "workspaces" list.
    payload.pop("projects", None)
    payload.update(schema_version=_REGISTRY_SCHEMA_VERSION, workspaces=workspaces)
    durable_publish(path, encode_json(payload) + b"\n", replace=True)


def corsi_home(home: str | Path | None = None) -> Path:
    """Resolve the user-level CO-RSI home directory (CORSI_HOME or ~/.corsi)."""
    return corsi_home_dir(home)


def config_dir(home: str | Path | None = None) -> Path:
    """Return the user-level configuration directory under CORSI_HOME."""
    return corsi_home(home) / "config"


def default_runs_dir(home: str | Path | None = None) -> Path:
    """Return the default runs directory under CORSI_HOME for unbound runs."""
    return corsi_home(home) / "runs"


def workspaces_registry_path(home: str | Path | None = None) -> Path:
    """Return the path to workspaces.json under CORSI_HOME."""
    return corsi_home(home) / "workspaces.json"


def ensure_corsi_home(home: str | Path | None = None) -> Path:
    """Create CORSI_HOME, config/, and runs/ if they do not exist."""
    root = corsi_home(home)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    config_dir(root).mkdir(mode=0o700, parents=True, exist_ok=True)
    default_runs_dir(root).mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def make_workspace_id(resolved_path: Path) -> str:
    """Build a deterministic workspace identifier from a resolved directory path."""
    slug = re.sub(r"[^a-z0-9]+", "-", resolved_path.name.lower()).strip("-") or "workspace"
    digest = hashlib.sha256(str(resolved_path).encode("utf-8")).hexdigest()[:8]
    return f"{slug[:32]}-{digest}"


def _default_workspace_entry(home: str | Path | None = None) -> dict[str, Any]:
    root = corsi_home(home)
    runs_path = default_runs_dir(root)
    return {
        "id": DEFAULT_WORKSPACE_ID,
        "name": "Default",
        "path": str(root),
        "kind": "default",
        "runs_dir": str(runs_path),
        "created_at": None,
        "last_used_at": None,
    }


def workspace_project_id(resolved_path: Path) -> str:
    """Compute the 24-char project identifier shared with AssistantStore."""
    return hashlib.sha256(str(resolved_path.resolve()).encode("utf-8")).hexdigest()[:24]


def _read_registry_raw(path: Path) -> list[dict[str, Any]]:
    _check_registry_path(path)
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(payload, dict):
        return []
    entries: list[dict[str, Any]] = []
    seen_paths: set[str] = set()

    def _norm_key(raw: str) -> str:
        candidate = Path(raw.strip()).expanduser()
        try:
            return str(candidate.resolve()) if candidate.is_absolute() else raw.strip()
        except OSError:
            return raw.strip()

    items = payload.get("workspaces")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                raw_path = item.get("path") or item.get("workspace_root")
                if isinstance(raw_path, str) and raw_path.strip():
                    seen_paths.add(_norm_key(raw_path))
                entries.append(item)
    legacy = payload.get("projects")
    if isinstance(legacy, list):
        for item in legacy:
            if not isinstance(item, dict):
                continue
            raw_path = item.get("workspace_root") or item.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                continue
            norm_key = _norm_key(raw_path)
            if norm_key in seen_paths:
                continue
            seen_paths.add(norm_key)
            entries.append(
                {
                    "path": raw_path,
                    "name": item.get("name"),
                    "project_id": item.get("project_id"),
                    "kind": "project",
                }
            )
    return entries


def _official_workspace_path(home: str | Path | None = None) -> Path:
    return corsi_home(home) / "workspaces" / "official"


def _legacy_host_archive(resolved_path: Path, *, home: str | Path | None = None) -> Path | None:
    if resolved_path == _official_workspace_path(home):
        return None
    archive = default_runs_dir(home) / ".hosts" / workspace_project_id(resolved_path)
    try:
        if archive.is_dir() and not archive.is_symlink() and archive.resolve() == archive:
            return archive
    except OSError:
        return None
    return None


def _normalize_entry(entry: dict[str, Any], *, home: str | Path | None = None) -> dict[str, Any] | None:
    raw_path = entry.get("path") or entry.get("workspace_root")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    try:
        resolved = Path(raw_path).expanduser().resolve()
    except OSError:
        return None
    raw_id = entry.get("id")
    ws_id = raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else make_workspace_id(resolved)
    kind = entry.get("kind")
    if not isinstance(kind, str) or kind not in ("default", "project"):
        kind = "default" if ws_id == DEFAULT_WORKSPACE_ID else "project"
    raw_runs = entry.get("runs_dir")
    if isinstance(raw_runs, str) and raw_runs.strip():
        try:
            runs_dir = Path(raw_runs).expanduser().resolve()
        except OSError:
            return None
    elif kind == "default" or resolved == _official_workspace_path(home):
        runs_dir = default_runs_dir(home)
    else:
        runs_dir = resolved / "local_runs"
    raw_name = entry.get("name")
    name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else resolved.name or ws_id
    return {
        "id": ws_id,
        "name": name,
        "path": str(resolved),
        "kind": kind,
        "runs_dir": str(runs_dir),
        "created_at": entry.get("created_at") if isinstance(entry.get("created_at"), str) else None,
        "last_used_at": entry.get("last_used_at") if isinstance(entry.get("last_used_at"), str) else None,
    }


def load_workspaces(*, home: str | Path | None = None, include_default: bool = True) -> list[dict[str, Any]]:
    """Load registered workspaces from workspaces.json with normalized fields."""
    reg_path = workspaces_registry_path(home)
    normalized: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for raw_entry in _read_registry_raw(reg_path):
        item = _normalize_entry(raw_entry, home=home)
        if item is None:
            continue
        item_id = str(item.get("id") or "")
        if item_id in seen_ids:
            continue
        if item_id == DEFAULT_WORKSPACE_ID and not include_default:
            continue
        seen_ids.add(item_id)
        normalized.append(item)
    if include_default and DEFAULT_WORKSPACE_ID not in seen_ids:
        normalized.insert(0, _default_workspace_entry(home))
    return normalized


def register_workspace(
    path: str | Path,
    *,
    name: str | None = None,
    home: str | Path | None = None,
    allow_missing: bool = False,
) -> dict[str, Any]:
    """Register or touch a local project directory in workspaces.json atomically."""
    resolved = Path(path).expanduser().resolve()
    if not allow_missing and (not resolved.exists() or not resolved.is_dir()):
        raise ValueError(f"Workspace path must be an existing directory: {resolved}")
    root = ensure_corsi_home(home)
    reg_path = workspaces_registry_path(root)
    lock_path = _check_lock_path(reg_path)
    runs_dir = default_runs_dir(root) if resolved == _official_workspace_path(root) else resolved / "local_runs"
    now = _now_iso()
    with FileLock(str(lock_path)):
        existing_raw = _read_registry_raw(reg_path)
        updated_entries: list[dict[str, Any]] = []
        target_entry: dict[str, Any] | None = None
        for raw in existing_raw:
            item = _normalize_entry(raw, home=root)
            if item is None:
                continue
            if item.get("path") == str(resolved) and item.get("kind") != "default":
                target_entry = {
                    **item,
                    "name": name.strip() if isinstance(name, str) and name.strip() else item.get("name"),
                    "last_used_at": now,
                }
                updated_entries.append(target_entry)
            else:
                updated_entries.append(item)
        if target_entry is None:
            target_entry = {
                "id": make_workspace_id(resolved),
                "name": name.strip() if isinstance(name, str) and name.strip() else resolved.name or str(resolved),
                "path": str(resolved),
                "kind": "project",
                "runs_dir": str(runs_dir),
                "created_at": now,
                "last_used_at": now,
            }
            updated_entries.append(target_entry)
        _write_registry(reg_path, updated_entries)
    return dict(target_entry)


def unregister_workspace(workspace_id_or_path: str | Path, *, home: str | Path | None = None) -> bool:
    """Remove a registered project workspace by id or path atomically."""
    root = corsi_home(home)
    reg_path = workspaces_registry_path(root)
    _check_registry_path(reg_path)
    if not reg_path.is_file():
        return False
    target_raw = str(workspace_id_or_path).strip()
    if target_raw == DEFAULT_WORKSPACE_ID:
        return False
    try:
        target_path = str(Path(workspace_id_or_path).expanduser().resolve())
    except OSError:
        target_path = ""
    lock_path = _check_lock_path(reg_path)
    with FileLock(str(lock_path)):
        kept: list[dict[str, Any]] = []
        removed = False
        for raw in _read_registry_raw(reg_path):
            item = _normalize_entry(raw, home=root)
            if item is None:
                continue
            is_match = (
                item.get("id") == target_raw or (bool(target_path) and item.get("path") == target_path)
            ) and item.get("kind") != "default"
            if is_match:
                removed = True
                continue
            kept.append(item)
        if removed:
            _write_registry(reg_path, kept)
    return removed


def list_run_roots(
    *,
    home: str | Path | None = None,
    extra_roots: Iterable[str | Path] = (),
    include_default: bool = True,
) -> list[dict[str, Any]]:
    """Return deduplicated run-root descriptors across default home and projects."""
    roots: list[dict[str, Any]] = []
    seen_runs_dirs: set[Path] = set()
    for workspace in load_workspaces(home=home, include_default=include_default):
        runs_dir_str = workspace.get("runs_dir")
        if not isinstance(runs_dir_str, str) or not runs_dir_str:
            continue
        resolved_runs = Path(runs_dir_str).expanduser().resolve()
        if resolved_runs in seen_runs_dirs:
            continue
        seen_runs_dirs.add(resolved_runs)
        roots.append(
            {
                "workspace_id": workspace.get("id"),
                "workspace_name": workspace.get("name"),
                "workspace_path": workspace.get("path"),
                "workspace_kind": workspace.get("kind"),
                "runs_dir": str(resolved_runs),
            }
        )
        ws_path_str = workspace.get("path")
        if workspace.get("kind") == "project" and isinstance(ws_path_str, str) and ws_path_str:
            legacy_host = _legacy_host_archive(Path(ws_path_str), home=home)
            if legacy_host is not None and legacy_host not in seen_runs_dirs:
                seen_runs_dirs.add(legacy_host)
                roots.append(
                    {
                        "workspace_id": workspace.get("id"),
                        "workspace_name": workspace.get("name"),
                        "workspace_path": workspace.get("path"),
                        "workspace_kind": workspace.get("kind"),
                        "runs_dir": str(legacy_host),
                    }
                )
    for extra in extra_roots:
        resolved_extra = Path(extra).expanduser().resolve()
        if resolved_extra in seen_runs_dirs:
            continue
        seen_runs_dirs.add(resolved_extra)
        ws_root = resolved_extra.parent if resolved_extra.name == "local_runs" else resolved_extra
        roots.append(
            {
                "workspace_id": make_workspace_id(ws_root),
                "workspace_name": ws_root.name or str(ws_root),
                "workspace_path": str(ws_root),
                "workspace_kind": "project",
                "runs_dir": str(resolved_extra),
            }
        )
    return roots
