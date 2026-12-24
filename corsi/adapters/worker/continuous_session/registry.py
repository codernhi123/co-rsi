# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Resolve explicit, trusted driver extensions and the unified ACP session driver."""

from __future__ import annotations

import importlib
import inspect
import re
from pathlib import Path

from corsi.adapters.worker.continuous_session.driver import DriverCapabilities, SessionDriver


def builtin_driver(backend):
    """Return the unified ACP session driver for any ACP-capable Worker Harness."""
    from corsi.harness.registry import HARNESSES

    selected = HARNESSES.get(backend)
    if selected is None or not selected.capabilities.supports_session:
        return None
    return {
        "module": "corsi.adapters.worker.continuous_session.acp_driver",
        "name": "AcpSessionDriver",
    }


def resolve_driver(backend: str, adapter: dict | None = None) -> tuple[SessionDriver, dict]:
    """Resolve a built-in or an explicitly configured host-side Python class.

    This is trusted operator configuration, never Agent-provided input. An
    unknown backend does not fall back to a shell command or a fresh session.
    """
    if not isinstance(backend, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", backend):
        raise ValueError("Invalid Agent session backend name")
    if adapter is None:
        adapter = builtin_driver(backend)
        if adapter is None:
            raise ValueError(
                f"No session adapter is enabled for {backend}. "
                "Implement SessionDriver and specify adapter.module and adapter.name."
            )
    invalid = "A session adapter requires Python module and class name"
    if not isinstance(adapter, dict) or set(adapter) != {"module", "name"}:
        raise ValueError(invalid)
    module, name = adapter["module"], adapter["name"]
    if not isinstance(module, str) or not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", module):
        raise ValueError(invalid)
    if not isinstance(name, str) or not name.isidentifier():
        raise ValueError(invalid)
    cls = getattr(importlib.import_module(adapter["module"]), adapter["name"], None)
    if not inspect.isclass(cls) or not issubclass(cls, SessionDriver):
        raise ValueError("Session adapter must implement SessionDriver")
    params = inspect.signature(cls.__init__).parameters
    driver = cls(backend=backend) if "backend" in params else cls()
    if driver.backend != backend or not isinstance(driver.capabilities, DriverCapabilities):
        raise ValueError("Session adapter backend or capabilities do not match")
    return driver, dict(adapter)


def driver_sources(driver: SessionDriver) -> tuple[Path, ...]:
    """Always freeze adapter source plus its declared implementation files."""
    source = inspect.getsourcefile(type(driver))
    if not source:
        raise ValueError("Session adapter must have inspectable Python source")
    paths = {Path(source).resolve(), *(Path(p).resolve() for p in driver.implementation_files())}
    if any(not p.is_file() for p in paths):
        raise ValueError("Session adapter implementation file is missing")
    return tuple(sorted(paths))
