# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared native Benchmark class loading and namespaced preparation context."""

from __future__ import annotations

from typing import Any

from corsi.adapters.benchmark.binding import resolve_reference, resolve_type


def normalize_native_reference(reference: Any, *, label: str = "Native benchmark") -> dict[str, Any]:
    """Normalize a `use/variant/config` or `module/name/config` Benchmark reference."""
    if not isinstance(reference, dict):
        raise ValueError(f"{label} reference must be a mapping")
    if "use" not in reference and "config" not in reference:
        raise ValueError(f"{label} requires module, name and config")
    resolved = resolve_reference(reference)
    return {
        "module": resolved.get("module"),
        "name": resolved.get("name"),
        "config": resolved.get("config", {}),
    }


def load_native_class(reference: dict[str, Any]) -> type:
    """Resolve and import the Benchmark class referenced by `use` or `module/name`."""
    return resolve_type(reference)


class NamespacedPreparation:
    """Prefix public/ and private/ preparation artifact writes with a child namespace."""

    def __init__(self, parent: Any, name: str) -> None:
        self.parent = parent
        self.name = name

    def __getattr__(self, key: str) -> Any:
        return getattr(self.parent, key)

    def path(self, rel_path: str) -> str:
        kind, relative = rel_path.split("/", 1)
        return f"{kind}/{self.name}/{relative}"

    def write_json(self, rel_path: str, value: Any) -> Any:
        return self.parent.write_json(self.path(rel_path), value)

    def write_bytes(self, rel_path: str, value: bytes) -> Any:
        return self.parent.write_bytes(self.path(rel_path), value)
