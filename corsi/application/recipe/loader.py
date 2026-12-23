# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unified user-facing configuration detection, strategy inference, and loading."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from corsi.application.experiment import _config_path
from corsi.contracts.methods import (
    _COMPONENT_RCA_DIAGNOSE as _COMPONENT_RCA_DIAGNOSE,
)
from corsi.contracts.methods import (
    _COMPONENT_RCA_OPTIMIZE as _COMPONENT_RCA_OPTIMIZE,
)
from corsi.contracts.methods import (
    FLOW_STRATEGIES as FLOW_STRATEGIES,
)
from corsi.contracts.methods import (
    infer_strategy as infer_strategy,
)
from corsi.substrate.yaml_config import load_configuration

ConfigKind = Literal["agent", "workspace"]
RunMode = Literal["baseline", "evolution"]


class ConfigLoadError(ValueError):
    """Raised when configuration type detection or routing fails."""


@dataclass(frozen=True)
class LoadedConfig:
    """Normalized configuration returned by the unified loader."""

    kind: ConfigKind
    path: Path
    config: dict[str, Any]
    warnings: list[dict[str, str]]
    resolved: Any
    provenance: dict[str, str] = field(default_factory=dict)


def run_mode(config: Mapping[str, Any]) -> RunMode:
    """Derive execution mode directly from the canonical configuration."""
    loop = config.get("loop")
    orchestrator = config.get("orchestrator")
    zero_attempts = isinstance(loop, Mapping) and loop.get("max_attempts") == 0
    is_eval_flow = orchestrator is None or (
        isinstance(orchestrator, Mapping) and orchestrator.get("use") == "evaluation"
    )
    if zero_attempts or is_eval_flow:
        return "baseline"
    return "evolution"


def detect_config_kind(mapping: Any) -> ConfigKind:
    """Detect whether a parsed configuration targets an Agent or Workspace."""
    if not isinstance(mapping, Mapping):
        raise ConfigLoadError("Configuration must be a mapping")
    if "extends" in mapping:
        raise ConfigLoadError(
            "Legacy 'extends' inheritance is no longer supported; use a single YAML with target.kind"
        )
    target = mapping.get("target")
    if isinstance(target, Mapping) and "kind" in target:
        kind = target["kind"]
        if kind in ("agent", "workspace"):
            return kind
        raise ConfigLoadError(f"target.kind: expected 'agent' or 'workspace', got {kind!r}")
    if "agent" in mapping:
        raise ConfigLoadError("Top-level 'agent' is no longer supported; use target.kind: 'agent'")
    raise ConfigLoadError("Configuration must declare target.kind: 'agent' or 'workspace'")


def detect_config_kind_from_path(
    path: str | Path,
    *,
    content: bytes | str | None = None,
) -> ConfigKind:
    """Read a YAML configuration and detect its target kind."""
    resolved = _config_path(path)
    if content is None:
        raw = resolved.resolve(strict=True).read_bytes()
    else:
        raw = content.encode("utf-8") if isinstance(content, str) else content
    data = load_configuration(raw)
    return detect_config_kind(data)


def load_config(
    path: str | Path,
    *,
    content: bytes | str | None = None,
    components: bool = False,
    validation_timeout: float = 20,
    registry=None,
    cancelled=lambda: False,
) -> LoadedConfig:
    """Load and normalize any user-authored configuration through the unified entrypoint."""
    resolved_path = _config_path(path)
    if content is None:
        raw: bytes = resolved_path.resolve(strict=True).read_bytes()
    else:
        raw = content.encode("utf-8") if isinstance(content, str) else content
    kind = detect_config_kind(load_configuration(raw))
    if kind == "agent":
        from corsi.application.experiment import load_experiment

        resolved = load_experiment(resolved_path, content=raw)
        return LoadedConfig(
            kind="agent",
            path=resolved_path,
            config=resolved["config"],
            warnings=list(resolved.get("warnings", ())),
            resolved=resolved,
            provenance=dict(resolved.get("provenance", {})),
        )
    from corsi.kernel.recipe import load_recipe

    resolved = load_recipe(
        resolved_path,
        content=raw,
        validation_timeout=validation_timeout,
        registry=registry,
        components=components,
        cancelled=cancelled,
    )
    return LoadedConfig(
        kind="workspace",
        path=resolved_path,
        config=resolved.config,
        warnings=list(resolved.warnings),
        resolved=resolved,
        provenance=dict(resolved.provenance),
    )
