# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Canonical resolved recipe and warning contracts shared across layers."""

from __future__ import annotations

import copy
import math
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any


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


def fields(value, defaults, required=()):
    """Validate a string-keyed mapping against default and required keys."""
    if not isinstance(value, dict) or any(not isinstance(k, str) for k in value):
        raise ConfigurationError("", "Expected a string-keyed mapping")
    unknown = set(value) - set(defaults) - set(required)
    if unknown:
        raise ConfigurationError(sorted(unknown)[0], "Unknown field")
    missing = set(required) - set(value)
    if missing:
        raise ConfigurationError(sorted(missing)[0], "Required field")
    result = copy.deepcopy(defaults)
    result.update(copy.deepcopy(value))
    return result


def integer(value, path, minimum=None):
    """Validate an integer value with optional lower bound."""
    if type(value) is not int or (minimum is not None and value < minimum):
        raise ConfigurationError(path, "Invalid integer or range")
    return value


def number(value, path, minimum=0, *, inclusive=False):
    """Validate a finite numeric value with optional lower bound."""
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ConfigurationError(path, "Expected a finite number")
    if value < minimum or (not inclusive and value == minimum):
        raise ConfigurationError(path, "Number outside allowed range")
    return value


def text(value, path):
    """Validate nonempty text."""
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError(path, "Expected nonempty text")
    return value


def normalize_pythonpath(raw: Any, *, base_dir: Path | None) -> list[str]:
    """Validate and resolve explicit pythonpath entries relative to base_dir."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ConfigurationError("pythonpath", "Expected a list of directory paths")
    anchor = Path(base_dir).resolve() if base_dir is not None else Path.cwd().resolve()
    resolved: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        entry = text(item, f"pythonpath[{index}]").strip()
        candidate = Path(entry).expanduser()
        if not candidate.is_absolute():
            candidate = anchor / candidate
        try:
            final = candidate.resolve(strict=False)
        except OSError as exc:
            raise ConfigurationError(f"pythonpath[{index}]", f"Invalid directory path: {exc}") from None
        if final == final.parent:
            raise ConfigurationError(f"pythonpath[{index}]", f"Filesystem root is not allowed: {final}")
        if not final.exists() or not final.is_dir():
            raise ConfigurationError(f"pythonpath[{index}]", f"Directory does not exist: {final}")
        final_str = str(final)
        if final_str not in seen:
            seen.add(final_str)
            resolved.append(final_str)
    return resolved


def suggest_pythonpath_hint(module_name: str, base_dir: Path | None) -> str | None:
    """Return an actionable hint when a missing module exists inside the recipe workspace."""
    if base_dir is None or not isinstance(module_name, str) or not module_name:
        return None
    top = module_name.split(".", 1)[0]
    if not top or not top.isidentifier():
        return None
    try:
        resolved_base = str(Path(base_dir).expanduser().resolve())
    except OSError:
        return None
    root = Path(resolved_base)
    if (root / top / "__init__.py").is_file() or (root / f"{top}.py").is_file():
        return f"Module '{top}' exists in workspace directory; add 'pythonpath: [\".\"]' to recipe.yaml"
    return None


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


@dataclass(frozen=True, kw_only=True)
class OrchestratorRef:
    """Canonical orchestrator identity shared across layers without circular imports."""

    use: str | None = None
    module: str | None = None
    name: str | None = None
    normal_endings: tuple[str, ...] = ()

    @property
    def is_builtin(self) -> bool:
        return self.use is not None and self.module is None

    @property
    def is_external(self) -> bool:
        return self.module is not None

    @property
    def display_name(self) -> str:
        if self.use is not None:
            return self.use
        if self.module is not None:
            return f"{self.module}:{self.name or 'Orchestrator'}"
        return "default"

    @property
    def key(self) -> str:
        return self.display_name

    def to_config_fields(self) -> dict[str, Any]:
        """Serialize identity fields while keeping built-in archives byte-compatible."""
        if self.is_external:
            return {
                "module": self.module,
                "name": self.name or "Orchestrator",
                "normal_endings": list(self.normal_endings),
            }
        return {"use": self.use if self.use is not None else "default"}


def orchestrator_ref(flow: OrchestratorRef | Mapping[str, Any] | str | None) -> OrchestratorRef:
    """Normalize a string alias, raw/frozen orchestrator mapping, or ref into OrchestratorRef."""
    if isinstance(flow, OrchestratorRef):
        return flow
    if flow is None:
        return OrchestratorRef(use="default")
    if isinstance(flow, str):
        if ":" in flow:
            module, name = flow.split(":", 1)
            return OrchestratorRef(module=module, name=name or "Orchestrator")
        return OrchestratorRef(use=flow)
    if isinstance(flow, Mapping):
        module = flow.get("module")
        if module is not None:
            raw_endings = flow.get("normal_endings") or ()
            endings = tuple(str(item) for item in raw_endings) if isinstance(raw_endings, (list, tuple)) else ()
            raw_name = flow.get("name")
            name = raw_name if isinstance(raw_name, str) and raw_name else "Orchestrator"
            return OrchestratorRef(module=str(module), name=name, normal_endings=endings)
        use = flow.get("use")
        return OrchestratorRef(use=str(use) if use is not None else "default")
    raise ConfigurationError("orchestrator", "Expected an orchestrator name, mapping, or OrchestratorRef")


def orchestrator_display_name(
    flow: OrchestratorRef | Mapping[str, Any] | str | None,
    *,
    default: str | None = "default",
) -> str | None:
    """Return the human-readable identifier for built-in or external orchestrators."""
    if isinstance(flow, Mapping) and flow.get("use") is None and flow.get("module") is None:
        return default
    return orchestrator_ref(flow).display_name


def orchestrator_key(flow: OrchestratorRef | Mapping[str, Any] | str | None) -> str:
    """Return the canonical storage/log key for built-in or external orchestrators."""
    return orchestrator_ref(flow).key
