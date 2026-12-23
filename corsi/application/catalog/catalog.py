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
