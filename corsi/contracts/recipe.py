# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Canonical resolved recipe and warning contracts shared across layers."""

from __future__ import annotations

import copy
import math
from pathlib import Path


class ConfigurationError(ValueError):
    def __init__(self, path, reason):
        self.path, self.reason = path, reason
        super().__init__(f"{path}: {reason}")


def config_warning(path: str, reason: str) -> dict[str, str]:
    """Create a structured non-blocking configuration warning."""
    return {"level": "warn", "path": path, "reason": reason}


def format_warning(item, *, include_level: bool = True) -> str:
    """Format a structured configuration warning for user-facing stderr and reports."""
    prefix = f"{item['path']}: " if item.get("path") else ""
    body = f"{prefix}{item['reason']}"
    return f"[WARN] {body}" if include_level else body


def dedupe_warnings(items) -> list[dict[str, str]]:
    """Deduplicate structured warnings while preserving order."""
    seen: set[tuple[str, str, str]] = set()
    result: list[dict[str, str]] = []
    for item in items or ():
        if not isinstance(item, dict):
            continue
        entry = {
            "level": str(item.get("level") or "warn"),
            "path": str(item.get("path") or ""),
            "reason": str(item.get("reason") or ""),
        }
        key = (entry["level"], entry["path"], entry["reason"])
        if entry["reason"] and key not in seen:
            seen.add(key)
            result.append(entry)
    return result


def json_copy(value, path=""):
    """Reject Python-only values rather than silently changing their meaning."""
    if isinstance(value, dict):
        if any(not isinstance(k, str) for k in value):
            raise ConfigurationError("", "JSON keys must be strings")
        return {k: json_copy(v, f"{path}.{k}".strip(".")) for k, v in value.items()}
    if isinstance(value, list):
        return [json_copy(v, f"{path}.{i}".strip(".")) for i, v in enumerate(value)]
    if value is None or isinstance(value, (str, int, bool)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    raise ConfigurationError(path, "Expected finite JSON data")


class ResolvedRecipe:
    """Detached validated recipe snapshot plus resolved component bindings."""

    def __init__(
        self,
        config,
        implementations,
        *,
        base_dir=None,
        input_resources=None,
        warnings=(),
        provenance=None,
    ):
        self.base_dir = Path(base_dir).resolve() if base_dir is not None else None
        self._config = json_copy(config)
        self._implementations = json_copy(implementations)
        self._input_resources = json_copy(input_resources)
        self._warnings = tuple(dedupe_warnings(warnings))
        self._provenance = json_copy(provenance or {})

    @property
    def config(self):
        return copy.deepcopy(self._config)

    @property
    def implementations(self):
        return copy.deepcopy(self._implementations)

    @property
    def execution_config(self):
        config = self.config
        requirements = self._implementations.get("target.adapter", {}).get("broker_requirements")
        if requirements is not None:
            config["target"]["broker_requirements"] = copy.deepcopy(requirements)
        return config

    @property
    def input_resources(self):
        return copy.deepcopy(self._input_resources)

    @property
    def warnings(self):
        return copy.deepcopy(self._warnings)

    @property
    def provenance(self):
        return copy.deepcopy(self._provenance)


def record_user_fields(mapping, prefix: str = "", provenance: dict[str, str] | None = None) -> dict[str, str]:
    """Record leaf dotted paths from a user-authored mapping with ``user`` provenance."""
    target = {} if provenance is None else provenance
    if not isinstance(mapping, dict):
        return target
    for key, value in mapping.items():
        path = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(value, dict) and value:
            record_user_fields(value, path, target)
        else:
            target[path] = "user"
    return target


def derive_provenance(
    raw_mapping,
    resolved_config,
    initial: dict[str, str] | None = None,
    *,
    default_source: str = "default:framework",
) -> dict[str, str]:
    """Populate field provenance for a resolved Recipe without overwriting prior entries."""
    provenance = dict(initial or {})
    if isinstance(raw_mapping, dict):
        record_user_fields(raw_mapping, "", provenance)
    if isinstance(resolved_config, dict):
        for section in ("target", "scope", "orchestrator", "worker", "loop", "evaluation"):
            value = resolved_config.get(section)
            if isinstance(value, dict):
                for key in value:
                    provenance.setdefault(f"{section}.{key}", default_source)
    return provenance
