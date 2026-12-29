# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Explicit registry for frozen dataclass request/result payloads on the wire."""

from __future__ import annotations

import dataclasses
import importlib
from typing import TypeVar

T = TypeVar("T", bound=type)

_WIRE_DATACLASSES: dict[str, type] = {}
_LAZY_WIRE_MODULES: dict[str, str] = {}


def register_wire_dataclass(cls: T) -> T:
    """Register a frozen dataclass for safe subprocess wire deserialization."""
    if not isinstance(cls, type) or not dataclasses.is_dataclass(cls):
        raise TypeError(f"wire_dataclass requires a dataclass type, got {cls!r}")
    params = getattr(cls, "__dataclass_params__", None)
    if params is None or not params.frozen:
        raise TypeError(f"wire_dataclass requires a frozen dataclass, got {cls.__name__}")
    name = cls.__name__
    existing = _WIRE_DATACLASSES.get(name)
    if existing is not None and existing is not cls:
        raise ValueError(
            f"Conflicting wire_dataclass name {name!r}: "
            f"{existing.__module__}.{existing.__qualname__} vs {cls.__module__}.{cls.__qualname__}"
        )
    _WIRE_DATACLASSES[name] = cls
    return cls


def wire_dataclass(cls: T) -> T:
    """Decorator registering a frozen dataclass for supervisor encode/decode."""
    return register_wire_dataclass(cls)


def _is_valid_corsi_module(module: str | None) -> bool:
    return bool(module) and module.startswith("corsi.") and all(part.isidentifier() for part in module.split("."))


def resolve_wire_dataclass(name: str, *, module: str | None = None) -> type | None:
    """Look up a registered wire dataclass by class name, lazily importing known modules."""
    cls = _WIRE_DATACLASSES.get(name)
    if cls is None and name in _LAZY_WIRE_MODULES:
        importlib.import_module(_LAZY_WIRE_MODULES[name])
        cls = _WIRE_DATACLASSES.get(name)
    if cls is None and _is_valid_corsi_module(module):
        importlib.import_module(module)  # type: ignore[arg-type]
        candidate = _WIRE_DATACLASSES.get(name)
        if candidate is not None and candidate.__module__ == module:
            cls = candidate
    return cls


__all__ = [
    "register_wire_dataclass",
    "resolve_wire_dataclass",
    "wire_dataclass",
]
