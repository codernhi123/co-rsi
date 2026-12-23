# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Lazy plugin registry for SandboxBackend providers without silent downgrade."""

from __future__ import annotations

import importlib
import importlib.metadata
import sys
from collections.abc import Callable
from typing import Any

from .protocol import IsolationLevel, SandboxBackend, SandboxUnavailableError

BACKEND_ENTRY_POINT_GROUP = "corsi.sandbox_backends"

_REQUIRED_METHODS = (
    "preflight",
    "capabilities",
    "create",
    "copy_in",
    "exec",
    "copy_out",
    "destroy",
)


def _validate_backend_instance(instance: Any, name: str) -> SandboxBackend:
    missing = [method for method in _REQUIRED_METHODS if not callable(getattr(instance, method, None))]
    if missing:
        raise SandboxUnavailableError(
            f"Backend {name!r} does not satisfy SandboxBackend protocol (missing: {', '.join(missing)})"
        )
    return instance


def _build_os_light_backend(*, platform: str | None = None, **kwargs: Any) -> SandboxBackend:
    target_platform = sys.platform if platform is None else platform
    if target_platform == "win32":
        raise SandboxUnavailableError("Pure native Windows is unsupported; use WSL2 + Docker")
    if target_platform.startswith("linux"):
        from .bwrap_linux import BwrapLinuxBackend

        return BwrapLinuxBackend(platform=target_platform, **kwargs)
    if target_platform == "darwin":
        from .seatbelt_darwin import SeatbeltDarwinBackend

        return SeatbeltDarwinBackend(platform=target_platform, **kwargs)
    raise SandboxUnavailableError(f"os_light backend unavailable on platform {target_platform!r}")


def _build_docker_backend(**kwargs: Any) -> SandboxBackend:
    from .docker_backend import DockerSandboxBackend

    return DockerSandboxBackend(**kwargs)


def _build_remote_broker_backend(**kwargs: Any) -> SandboxBackend:
    from .remote_broker import RemoteBrokerBackend

    return RemoteBrokerBackend(**kwargs)


def _load_entry_point_factory(name: str) -> Any | None:
    entries = importlib.metadata.entry_points()
    matched = [ep for ep in entries.select(group=BACKEND_ENTRY_POINT_GROUP) if ep.name == name]
    if not matched:
        return None
    try:
        return matched[0].load()
    except (ImportError, AttributeError, ValueError) as exc:
        raise SandboxUnavailableError(f"Unable to load sandbox entry point {name!r}: {exc}") from exc


class BackendRegistry:
    """Lazy, fail-closed registry mapping backend names, entry points, or import paths to builders."""

    def __init__(self) -> None:
        self._factories: dict[str, Callable[..., SandboxBackend]] = {}

    def register(self, name: str, factory: Callable[..., SandboxBackend], *, overwrite: bool = False) -> None:
        key = name.strip()
        if not key:
            raise ValueError("Backend name must not be empty")
        if key in self._factories and not overwrite:
            raise ValueError(f"Backend {key!r} is already registered")
        self._factories[key] = factory

    def registered_names(self) -> tuple[str, ...]:
        return tuple(sorted(self._factories))

    def create(self, name_or_import_path: str, **kwargs: Any) -> SandboxBackend:
        key = str(name_or_import_path).strip()
        if not key:
            raise SandboxUnavailableError("Backend identifier must not be empty")
        factory = self._factories.get(key)
        if factory is not None:
            return _validate_backend_instance(factory(**kwargs), key)
        if ":" in key:
            module_name, attr_name = key.split(":", 1)
            if not module_name or not attr_name:
                raise SandboxUnavailableError(f"Invalid backend import_path: {key!r}")
            try:
                module = importlib.import_module(module_name)
                target = getattr(module, attr_name)
            except (ImportError, AttributeError) as exc:
                raise SandboxUnavailableError(f"Unable to import backend {key!r}: {exc}") from exc
            instance = target(**kwargs) if callable(target) else target
            return _validate_backend_instance(instance, key)
        ep_target = _load_entry_point_factory(key)
        if ep_target is not None:
            instance = ep_target(**kwargs) if callable(ep_target) else ep_target
            return _validate_backend_instance(instance, key)
        raise SandboxUnavailableError(
            f"Unknown sandbox backend {key!r}; available built-ins: {', '.join(self.registered_names())}"
        )


_DEFAULT_REGISTRY = BackendRegistry()
_DEFAULT_REGISTRY.register("os_light", _build_os_light_backend)
_DEFAULT_REGISTRY.register("docker", _build_docker_backend)
_DEFAULT_REGISTRY.register("remote_broker", _build_remote_broker_backend)


def get_backend_registry() -> BackendRegistry:
    """Return the process-wide default SandboxBackend registry."""
    return _DEFAULT_REGISTRY


def create_backend(name_or_import_path: str, **kwargs: Any) -> SandboxBackend:
    """Instantiate a registered or import_path SandboxBackend without silent downgrade."""
    return _DEFAULT_REGISTRY.create(name_or_import_path, **kwargs)


def isolation_level_for_backend(
    backend_name: str,
    *,
    runtime: str | None = None,
    isolation_level: str | None = None,
) -> IsolationLevel:
    """Resolve the explicit IsolationLevel for a declarative backend selection."""
    name = backend_name.strip()
    allowed_levels = ("os_light", "runc", "runsc", "microvm")
    if isolation_level is not None:
        if isolation_level not in allowed_levels:
            raise SandboxUnavailableError(f"Unsupported isolation_level: {isolation_level!r}")
        if name == "os_light" and isolation_level != "os_light":
            raise SandboxUnavailableError("os_light backend requires isolation_level='os_light'")
        if name in ("docker", "remote_broker") and isolation_level not in ("runc", "runsc"):
            raise SandboxUnavailableError(f"{name} backend only supports 'runc' or 'runsc', got {isolation_level!r}")
        return isolation_level  # type: ignore[return-value]
    if name == "os_light":
        return "os_light"
    if name in ("docker", "remote_broker"):
        if runtime is None:
            return "runc"
        if runtime not in ("runc", "runsc"):
            raise SandboxUnavailableError(f"Unsupported Docker runtime: {runtime!r}")
        return runtime  # type: ignore[return-value]
    if runtime in allowed_levels:
        return runtime  # type: ignore[return-value]
    return "runc"
