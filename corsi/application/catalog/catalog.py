# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Resolve official CO-RSI examples from catalog.yaml."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import yaml

_CATALOG_DIR = Path(__file__).resolve().parent
_PACKAGE = _CATALOG_DIR.parents[1]
_SOURCE_ROOT = _PACKAGE.parent

READINESS_TIERS = ("zero_container", "local_venv", "container_image", "specialized_hw")


def _normalize_tier_record(key: str, entry: dict) -> dict:
    record = deepcopy(entry)
    record.setdefault("name", key)
    record["readiness_tier"] = record.get("readiness_tier")
    record["default_execution_mode"] = record.get("default_execution_mode")
    platforms = record.get("supported_platforms")
    record["supported_platforms"] = list(platforms) if isinstance(platforms, list) else []
    record["smoke_profile"] = record.get("smoke_profile")
    probes = record.get("preflight_probes")
    record["preflight_probes"] = deepcopy(probes) if isinstance(probes, list) else []
    record["setup_command"] = record.get("setup_command")
    raw_runnable_mode = record.get("runnable_mode")
    record["runnable_mode"] = raw_runnable_mode if raw_runnable_mode in ("recipe", "reference_only") else "recipe"
    notices = record.get("notices")
    record["notices"] = [str(item) for item in notices if str(item).strip()] if isinstance(notices, list) else []
    raw_modes = record.get("execution_modes")
    if isinstance(raw_modes, dict):
        normalized_modes: dict[str, dict] = {}
        for mode_name, mode_cfg in raw_modes.items():
            if not isinstance(mode_cfg, dict):
                continue
            item = deepcopy(mode_cfg)
            mode_platforms = item.get("supported_platforms")
            item["supported_platforms"] = list(mode_platforms) if isinstance(mode_platforms, list) else []
            mode_probes = item.get("preflight_probes")
            item["preflight_probes"] = deepcopy(mode_probes) if isinstance(mode_probes, list) else []
            if "runnable_mode" in item and item["runnable_mode"] in ("recipe", "reference_only"):
                item["runnable_mode"] = str(item["runnable_mode"])
            if "notices" in item:
                mode_notices = item["notices"]
                item["notices"] = (
                    [str(entry) for entry in mode_notices if str(entry).strip()]
                    if isinstance(mode_notices, list)
                    else []
                )
            normalized_modes[str(mode_name)] = item
        record["execution_modes"] = normalized_modes
    return record


def _resolve_root(root=None) -> Path:
    return _SOURCE_ROOT if root is None else Path(root)


def load_catalog(root=None) -> dict:
    """Load the official example catalog (YAML preferred, JSON fallback for legacy fixtures)."""
    base = _resolve_root(root)
    candidates = [
        base / "corsi" / "application" / "catalog" / "catalog.yaml",
        base / "examples" / "catalog.yaml",
        base / "corsi" / "examples" / "catalog.yaml",
        base / "examples" / "official_cases.json",
        base / "corsi" / "examples" / "official_cases.json",
        _CATALOG_DIR / "catalog.yaml",
    ]
    for candidate in candidates:
        if not candidate.is_file():
            continue
        raw = candidate.read_text(encoding="utf-8")
        if candidate.suffix == ".json":
            return json.loads(raw)
        loaded = yaml.safe_load(raw)
        return loaded if isinstance(loaded, dict) else {}
    raise FileNotFoundError(f"Missing official catalog under {base}")


def official_cases(root=None) -> dict:
    """Compatibility wrapper returning the catalog mapping."""
    return load_catalog(root=root)


def list_examples(*, distribution: str | None = None, maturity: str | None = None, root=None) -> list[dict]:
    """List official examples filtered by optional distribution or maturity."""
    catalog = load_catalog(root=root)
    items: list[dict] = []
    for key, entry in (catalog.get("examples") or {}).items():
        if not isinstance(entry, dict):
            continue
        record = deepcopy(entry)
        record.setdefault("name", key)
        if distribution and record.get("distribution") != distribution:
            continue
        if maturity and str(record.get("maturity", "")).lower() != maturity.lower():
            continue
        items.append(record)
    return items


def list_examples_with_tiers(
    *,
    readiness_tier: str | None = None,
    distribution: str | None = None,
    maturity: str | None = None,
    root=None,
) -> list[dict]:
    """List official examples enriched with normalized 4-tier readiness metadata."""
    if readiness_tier is not None and readiness_tier not in READINESS_TIERS:
        allowed = ", ".join(READINESS_TIERS)
        raise ValueError(f"Unknown readiness_tier: {readiness_tier!r} (expected one of: {allowed})")
    catalog = load_catalog(root=root)
    items: list[dict] = []
    for key, entry in (catalog.get("examples") or {}).items():
        if not isinstance(entry, dict):
            continue
        record = _normalize_tier_record(key, entry)
        if distribution and record.get("distribution") != distribution:
            continue
        if maturity and str(record.get("maturity", "")).lower() != maturity.lower():
            continue
        if readiness_tier is not None and record.get("readiness_tier") != readiness_tier:
            continue
        items.append(record)
    return items


def get_example(name: str, *, root=None) -> dict:
    """Return catalog metadata for one official example by name."""
    catalog = load_catalog(root=root)
    examples = catalog.get("examples") or {}
    if name not in examples or not isinstance(examples[name], dict):
        available = ", ".join(sorted(examples))
        raise ValueError(f"Unknown official example: {name!r} (available: {available})")
    record = deepcopy(examples[name])
    record.setdefault("name", name)
    return record
