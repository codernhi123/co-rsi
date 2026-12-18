# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Admission control, placement ticket, and per-task dynamic backend routing SPI."""

from __future__ import annotations

import importlib
import importlib.metadata
import math
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlsplit

from corsi.substrate.sandbox.backends.protocol import (
    IsolationLevel,
    SandboxBackend,
    SandboxSpec,
    SandboxUnavailableError,
)
from corsi.substrate.sandbox.backends.registry import create_backend

ADMISSION_ENTRY_POINT_GROUP = "corsi.sandbox_admissions"
_ALLOWED_ISOLATION_LEVELS = ("os_light", "runc", "runsc", "microvm")
_REQUIRED_ADMISSION_METHODS = ("acquire", "release")


def _is_valid_number(value: object, *, strictly_positive: bool = False) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    num = float(value)
    return math.isfinite(num) and (num > 0 if strictly_positive else num >= 0)


def _validate_http_url(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValueError(f"{name} must be a valid http(s) URL")
    cleaned = value.strip().rstrip("/")
    parsed = urlsplit(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"{name} must be a valid http(s) URL, got {value!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{name} must not embed credentials")
    return cleaned


@dataclass(frozen=True)
class PlacementTicket:
    """Scheduling placement and optional per-execution routing overrides."""

    ticket_id: str
    backend: str | None = None
    backend_options: Mapping[str, Any] = field(default_factory=dict)
    isolation_level: IsolationLevel | None = None
    vault_endpoint: str | None = None
    node_id: str | None = None
    lease_expires_at: float | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.ticket_id, str) or not self.ticket_id.strip() or "\x00" in self.ticket_id:
            raise ValueError("PlacementTicket.ticket_id must be a non-empty string")
        if self.backend is not None and (not isinstance(self.backend, str) or not self.backend.strip()):
            raise ValueError("PlacementTicket.backend must be non-empty when set")
        if not isinstance(self.backend_options, Mapping):
            raise ValueError("PlacementTicket.backend_options must be a mapping")
        if self.isolation_level is not None and self.isolation_level not in _ALLOWED_ISOLATION_LEVELS:
            raise ValueError(f"PlacementTicket.isolation_level must be one of {_ALLOWED_ISOLATION_LEVELS}")
        if self.vault_endpoint is not None:
            _validate_http_url(self.vault_endpoint, "PlacementTicket.vault_endpoint")
        if self.node_id is not None and (not isinstance(self.node_id, str) or not self.node_id.strip()):
            raise ValueError("PlacementTicket.node_id must be non-empty when set")
        if self.lease_expires_at is not None and not _is_valid_number(
            self.lease_expires_at, strictly_positive=True
        ):
            raise ValueError("PlacementTicket.lease_expires_at must be a finite positive timestamp")
        if not isinstance(self.metadata, Mapping):
            raise ValueError("PlacementTicket.metadata must be a mapping")


@runtime_checkable
class AdmissionController(Protocol):
    """Plug-in SPI mediating central scheduling admission and per-task node/backend routing."""

    async def acquire(self, spec: SandboxSpec, *, queue_timeout_sec: float | None = None) -> PlacementTicket:
        """Reserve concurrency/resource capacity for spec and return its PlacementTicket."""

    async def release(self, ticket: PlacementTicket) -> None:
        """Release capacity reserved by ticket; implementations should be idempotent."""


class LocalDirectAdmission:
    """Zero-overhead default AdmissionController passing straight through to configured backend."""

    @staticmethod
    async def acquire(spec: SandboxSpec, *, queue_timeout_sec: float | None = None) -> PlacementTicket:
        del spec
        if queue_timeout_sec is not None and not _is_valid_number(queue_timeout_sec):
            raise ValueError(f"queue_timeout_sec must be finite and >= 0, got {queue_timeout_sec!r}")
        return PlacementTicket(ticket_id=f"local-{uuid.uuid4().hex[:12]}")

    @staticmethod
    async def release(ticket: PlacementTicket) -> None:
        del ticket


def resolve_ticket_backend(default_backend: SandboxBackend, ticket: PlacementTicket) -> SandboxBackend:
    """Resolve the SandboxBackend instance for this execution from ticket routing overrides."""
    if ticket.backend is None:
        if ticket.backend_options:
            raise SandboxUnavailableError("PlacementTicket sets backend_options without specifying backend")
        return default_backend
    return create_backend(ticket.backend, **dict(ticket.backend_options))


def _validate_admission_instance(instance: Any, name: str) -> AdmissionController:
    missing = [method for method in _REQUIRED_ADMISSION_METHODS if not callable(getattr(instance, method, None))]
    if missing:
        raise SandboxUnavailableError(
            f"Admission {name!r} does not satisfy AdmissionController protocol (missing: {', '.join(missing)})"
        )
    return instance


def _load_admission_entry_point(name: str) -> Any | None:
    entries = importlib.metadata.entry_points()
    matched = [ep for ep in entries.select(group=ADMISSION_ENTRY_POINT_GROUP) if ep.name == name]
    if not matched:
        return None
    try:
        return matched[0].load()
    except (ImportError, AttributeError, ValueError) as exc:
        raise SandboxUnavailableError(f"Unable to load admission entry point {name!r}: {exc}") from exc


class AdmissionRegistry:
    """Lazy, fail-closed registry mapping admission names, entry points, or import paths."""

    def __init__(self) -> None:
        self._factories: dict[str, Callable[..., AdmissionController]] = {}

    def register(self, name: str, factory: Callable[..., AdmissionController], *, overwrite: bool = False) -> None:
        key = name.strip()
        if not key:
            raise ValueError("Admission name must not be empty")
        if key in self._factories and not overwrite:
            raise ValueError(f"Admission {key!r} is already registered")
        self._factories[key] = factory

    def registered_names(self) -> tuple[str, ...]:
        return tuple(sorted(self._factories))

    def create(self, name_or_import_path: str, **kwargs: Any) -> AdmissionController:
        key = str(name_or_import_path).strip()
        if not key:
            raise SandboxUnavailableError("Admission identifier must not be empty")
        factory = self._factories.get(key)
        if factory is not None:
            return _validate_admission_instance(factory(**kwargs), key)
        if ":" in key:
            module_name, attr_name = key.split(":", 1)
            if not module_name or not attr_name:
                raise SandboxUnavailableError(f"Invalid admission import_path: {key!r}")
            try:
                module = importlib.import_module(module_name)
                target = getattr(module, attr_name)
            except (ImportError, AttributeError) as exc:
                raise SandboxUnavailableError(f"Unable to import admission {key!r}: {exc}") from exc
            instance = target(**kwargs) if callable(target) else target
            return _validate_admission_instance(instance, key)
        ep_target = _load_admission_entry_point(key)
        if ep_target is not None:
            instance = ep_target(**kwargs) if callable(ep_target) else ep_target
            return _validate_admission_instance(instance, key)
        raise SandboxUnavailableError(
            f"Unknown sandbox admission {key!r}; available built-ins: {', '.join(self.registered_names())}"
        )


_DEFAULT_ADMISSION_REGISTRY = AdmissionRegistry()
_DEFAULT_ADMISSION_REGISTRY.register("local", LocalDirectAdmission)


def get_admission_registry() -> AdmissionRegistry:
    """Return the process-wide lazy AdmissionRegistry."""
    return _DEFAULT_ADMISSION_REGISTRY


def register_admission(
    name: str,
    factory: Callable[..., AdmissionController],
    *,
    overwrite: bool = False,
) -> None:
    """Register a custom AdmissionController factory cleanly into the global registry."""
    _DEFAULT_ADMISSION_REGISTRY.register(name, factory, overwrite=overwrite)


def create_admission(name_or_import_path: str, **kwargs: Any) -> AdmissionController:
    """Create and validate an AdmissionController by registered name, entry point, or import path."""
    return _DEFAULT_ADMISSION_REGISTRY.create(name_or_import_path, **kwargs)


def registered_admissions() -> tuple[str, ...]:
    """Return all built-in and explicitly registered AdmissionController names."""
    return _DEFAULT_ADMISSION_REGISTRY.registered_names()
