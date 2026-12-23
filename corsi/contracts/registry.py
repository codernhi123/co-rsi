# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Operator registration and lookup contracts."""

import re
from dataclasses import dataclass

_STAGES = frozenset({"select", "rollout", "diagnose", "optimize", "filter", "gate", "experience"})


class RegistryError(ValueError):
    """An operator registration or lookup is invalid."""


@dataclass(frozen=True)
class OperatorEntry:
    stage: str
    name: str
    module: str
    implementation: str
    scope: str = "generic"
    bind_backend: bool = False


def _check_stage(stage: str) -> None:
    if not isinstance(stage, str) or stage not in _STAGES:
        raise RegistryError(f"Unknown operator stage: {stage!r}")


def _check_name(stage: str, name: str) -> None:
    if not isinstance(name, str) or re.fullmatch(r"[a-z][a-z0-9_]*", name) is None:
        raise RegistryError(f"Invalid operator name for stage {stage!r}: {name!r}")


class OperatorRegistry:
    """Instance-owned names; populate before loading a Recipe."""

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str], OperatorEntry] = {}

    def register(
        self,
        stage: str,
        name: str,
        *,
        module: str,
        implementation: str,
        scope: str = "generic",
        bind_backend: bool = False,
    ) -> None:
        """Register a reference without importing or validating its implementation."""
        _check_stage(stage)
        _check_name(stage, name)
        if scope not in ("generic", "specialized"):
            raise RegistryError("scope must be generic or specialized")
        for field, value in (("module", module), ("implementation", implementation)):
            if not isinstance(value, str) or not all(p.isidentifier() for p in value.split(".")):
                raise RegistryError(f"Invalid {field} for operator {stage}/{name}")
        key = (stage, name)
        if key in self._entries:
            raise RegistryError(f"Operator already registered: {stage}/{name}")
        self._entries[key] = OperatorEntry(stage, name, module, implementation, scope, bool(bind_backend))

    def resolve(self, stage: str, name: str) -> OperatorEntry:
        """Resolve within one stage; unknown names never fall back to another stage."""
        _check_stage(stage)
        _check_name(stage, name)
        try:
            return self._entries[stage, name]
        except KeyError:
            raise RegistryError(f"Unknown operator: {stage}/{name}") from None

    def list(self, stage: str | None = None, *, scope: str | None = None) -> tuple[OperatorEntry, ...]:
        """Return immutable entries sorted by stage and name, without importing code."""
        if stage is not None:
            _check_stage(stage)
        if scope not in (None, "generic", "specialized"):
            raise RegistryError("scope must be generic or specialized")
        entries = []
        for key in sorted(self._entries):
            if stage is not None and key[0] != stage:
                continue
            entry = self._entries[key]
            if scope is None or entry.scope == scope:
                entries.append(entry)
        return tuple(entries)


__all__ = ["OperatorEntry", "OperatorRegistry", "RegistryError"]
