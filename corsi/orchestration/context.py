# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Separate algorithm configuration, operator bindings and runtime capabilities."""

from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class OrchestrationContext:
    config: Mapping
    operators: object
    runtime: object
    root: str


def runtime_seed(runtime, config=None) -> int:
    """Return explicit config seed if set, otherwise runtime.run_seed."""
    if isinstance(config, Mapping) and "seed" in config and config["seed"] is not None:
        return int(config["seed"])
    raw = getattr(runtime, "run_seed", None)
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    cfg = getattr(runtime, "config", None)
    if isinstance(cfg, Mapping) and isinstance(cfg.get("run_seed"), int) and not isinstance(cfg.get("run_seed"), bool):
        return int(cfg["run_seed"])
    return 0


def runtime_max_attempts(runtime) -> int | None:
    """Return positive runtime.max_attempts cap if configured, else None."""
    raw = getattr(runtime, "max_attempts", None)
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    return None
