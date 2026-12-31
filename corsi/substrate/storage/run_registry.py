# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Lightweight path-only recent-runs pointer registry under CORSI_HOME."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout

from corsi.substrate.storage._archive_storage import durable_publish, encode_json

RECENT_RUNS_SCHEMA_VERSION = 1
RECENT_RUNS_CAP = 200
_LOCK_TIMEOUT_SEC = 2.0


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def corsi_home_dir(home: str | Path | None = None) -> Path:
    """Resolve the user-level CO-RSI home directory (CORSI_HOME or ~/.corsi)."""
    if home is not None:
        return Path(home).expanduser().resolve()
    env_home = os.environ.get("CORSI_HOME")
    if env_home and env_home.strip():
        candidate = Path(env_home.strip()).expanduser()
        if not candidate.is_absolute():
            raise ValueError("CORSI_HOME 必须是绝对路径")
        return candidate.resolve()
    return (Path.home() / ".corsi").resolve()


def recent_runs_path(home: str | Path | None = None) -> Path:
    """Return the path to recent_runs.json under CORSI_HOME."""
    return corsi_home_dir(home) / "recent_runs.json"


def _run_dir_still_exists(run_dir: Path) -> bool:
    if not run_dir.is_dir():
        return False
    return (
        (run_dir / "archive.jsonl").is_file()
        or (run_dir / "run.lock").is_file()
        or (run_dir / "run-owner.json").is_file()
    )


def _read_recent_raw(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(payload, dict):
        return []
    items = payload.get("runs")
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict)]


def _normalize_recent_entry(entry: dict[str, Any]) -> dict[str, Any] | None:
    raw_dir = entry.get("run_dir")
    if not isinstance(raw_dir, str) or not raw_dir.strip():
        return None
    try:
        resolved = Path(raw_dir).expanduser().resolve()
    except OSError:
        return None
    last_seen = entry.get("last_seen_at")
    entry_source = entry.get("entry_source")
    return {
        "run_dir": str(resolved),
        "last_seen_at": last_seen if isinstance(last_seen, str) else None,
        "entry_source": entry_source if isinstance(entry_source, str) else None,
    }


def record_recent_run(
    run_dir: str | Path,
    *,
    home: str | Path | None = None,
    entry_source: str | None = None,
) -> bool:
    """Best-effort record a run directory pointer in ~/.corsi/recent_runs.json.

    Stores only path/timestamp/entry metadata — never run status. Prunes
    entries whose directories no longer exist and caps total rows.
    """
    try:
        resolved = Path(run_dir).expanduser().resolve()
        reg_path = recent_runs_path(home)
        reg_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        now = _now_iso()
        with FileLock(str(reg_path) + ".lock", timeout=_LOCK_TIMEOUT_SEC):
            kept: list[dict[str, Any]] = [
                {
                    "run_dir": str(resolved),
                    "last_seen_at": now,
                    "entry_source": entry_source if isinstance(entry_source, str) else None,
                }
            ]
            seen: set[str] = {str(resolved)}
            for raw in _read_recent_raw(reg_path):
                item = _normalize_recent_entry(raw)
                if item is None:
                    continue
                item_dir = item.get("run_dir")
                if not isinstance(item_dir, str) or item_dir in seen:
                    continue
                if not _run_dir_still_exists(Path(item_dir)):
                    continue
                seen.add(item_dir)
                kept.append(item)
                if len(kept) >= RECENT_RUNS_CAP:
                    break
            payload = {"schema_version": RECENT_RUNS_SCHEMA_VERSION, "runs": kept}
            durable_publish(reg_path, encode_json(payload) + b"\n", replace=True)
        return True
    except (OSError, ValueError, Timeout):
        return False


def _filter_recent_entries(raw_entries: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], bool]:
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    pruned = False
    for raw in raw_entries:
        item = _normalize_recent_entry(raw)
        if item is None:
            pruned = True
            continue
        item_dir = item.get("run_dir")
        if not isinstance(item_dir, str) or item_dir in seen:
            pruned = True
            continue
        if not _run_dir_still_exists(Path(item_dir)):
            pruned = True
            continue
        seen.add(item_dir)
        entries.append(item)
    return entries, pruned


def list_recent_runs(
    *,
    home: str | Path | None = None,
    prune_missing: bool = False,
) -> list[dict[str, Any]]:
    """Return existing recent run pointers from recent_runs.json."""
    reg_path = recent_runs_path(home)
    if not reg_path.is_file():
        return []
    if prune_missing:
        try:
            with FileLock(str(reg_path) + ".lock", timeout=_LOCK_TIMEOUT_SEC):
                entries, pruned = _filter_recent_entries(_read_recent_raw(reg_path))
                if pruned:
                    payload = {
                        "schema_version": RECENT_RUNS_SCHEMA_VERSION,
                        "runs": entries[:RECENT_RUNS_CAP],
                    }
                    durable_publish(reg_path, encode_json(payload) + b"\n", replace=True)
                return entries[:RECENT_RUNS_CAP]
        except (OSError, ValueError, Timeout):
            pass
    entries, _ = _filter_recent_entries(_read_recent_raw(reg_path))
    return entries[:RECENT_RUNS_CAP]
