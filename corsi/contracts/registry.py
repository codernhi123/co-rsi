# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Operator registration and lookup contracts."""

import re
from dataclasses import dataclass
from typing import Literal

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
    permission: Literal["readonly", "workspace_write"] = "readonly"
    execution_mode: Literal["in_process", "subprocess"] = "in_process"
    writes_insights: bool = False
    required_capabilities: tuple[str, ...] = ()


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
        self._role_entries: dict[tuple[str, str], OperatorEntry] = {}

    def register(
        self,
        stage: str,
        name: str,
        *,
        module: str,
        implementation: str,
        scope: str = "generic",
        bind_backend: bool = False,
        permission: Literal["readonly", "workspace_write"] | None = None,
        execution_mode: Literal["in_process", "subprocess"] | None = None,
        writes_insights: bool = False,
        required_capabilities: tuple[str, ...] = (),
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
        resolved_perm: Literal["readonly", "workspace_write"] = (
            ("workspace_write" if stage == "optimize" else "readonly") if permission is None else permission
        )
        resolved_mode: Literal["in_process", "subprocess"] = (
            ("subprocess" if stage in ("optimize", "diagnose") else "in_process")
            if execution_mode is None
            else execution_mode
        )
        if resolved_perm == "workspace_write" and writes_insights:
            raise RegistryError("EditOperator cannot declare writes_insights=True")
        self._entries[key] = OperatorEntry(
            stage,
            name,
            module,
            implementation,
            scope,
            bool(bind_backend),
            resolved_perm,
            resolved_mode,
            bool(writes_insights),
            tuple(required_capabilities),
        )

    def register_readonly_role(
        self,
        role: str,
        name: str,
        *,
        module: str,
        implementation: str,
        execution_mode: Literal["in_process", "subprocess"] = "in_process",
        writes_insights: bool = False,
        required_capabilities: tuple[str, ...] = (),
        scope: str = "generic",
    ) -> None:
        """Register an extended readonly operator role (e.g. module_router, distiller)."""
        if not isinstance(role, str) or re.fullmatch(r"[a-z][a-z0-9_]*", role) is None:
            raise RegistryError(f"Invalid extended role name: {role!r}")
        if role == "optimize":
            raise RegistryError("Extended readonly role cannot use reserved 'optimize' name")
        _check_name(role, name)
        if scope not in ("generic", "specialized"):
            raise RegistryError("scope must be generic or specialized")
        for field, value in (("module", module), ("implementation", implementation)):
            if not isinstance(value, str) or not all(p.isidentifier() for p in value.split(".")):
                raise RegistryError(f"Invalid {field} for operator {role}/{name}")
        key = (role, name)
        if key in self._role_entries:
            raise RegistryError(f"Role operator already registered: {role}/{name}")
        self._role_entries[key] = OperatorEntry(
            role,
            name,
            module,
            implementation,
            scope,
            False,
            "readonly",
            execution_mode,
            bool(writes_insights),
            tuple(required_capabilities),
        )

    def resolve_role(self, role: str, name: str) -> OperatorEntry:
        """Resolve an extended readonly role or fall back to standard stage entries."""
        entry = self._role_entries.get((role, name))
        if entry is not None:
            return entry
        if role in _STAGES:
            return self.resolve(role, name)
        raise RegistryError(f"Unknown operator role/name: {role}/{name}")

    def resolve(self, stage: str, name: str) -> OperatorEntry:
        """Resolve within one stage; unknown names never fall back to another stage."""
        _check_stage(stage)
        _check_name(stage, name)
        try:
            return self._entries[stage, name]
        except KeyError:
            raise RegistryError(f"Unknown operator: {stage}/{name}") from None

    def list(
        self,
        stage: str | None = None,
        *,
        scope: str | None = None,
        include_roles: bool = False,
    ) -> tuple[OperatorEntry, ...]:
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
        if include_roles and stage is None:
            for key in sorted(self._role_entries):
                entry = self._role_entries[key]
                if scope is None or entry.scope == scope:
                    entries.append(entry)
        return tuple(entries)

    def list_roles(self, role: str | None = None, *, scope: str | None = None) -> tuple[OperatorEntry, ...]:
        """Return registered extended readonly role entries sorted by role and name."""
        if scope not in (None, "generic", "specialized"):
            raise RegistryError("scope must be generic or specialized")
        entries = []
        for key in sorted(self._role_entries):
            if role is not None and key[0] != role:
                continue
            entry = self._role_entries[key]
            if scope is None or entry.scope == scope:
                entries.append(entry)
        return tuple(entries)


__all__ = ["OperatorEntry", "OperatorRegistry", "RegistryError"]
