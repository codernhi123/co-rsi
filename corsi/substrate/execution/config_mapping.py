# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pure substrate scheduling config resolution, cgroup resource detection, and defaults."""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .lifecycle import ClockBudget

PROFILES: dict[str, float] = {
    "conservative": 0.5,
    "balanced": 1.0,
    "aggressive": 1.5,
}


def _host_memory_mb() -> int:
    try:
        page_size = os.sysconf("SC_PAGE_SIZE")
        pages = os.sysconf("SC_PHYS_PAGES")
        if page_size > 0 and pages > 0:
            return max(256, int((page_size * pages) // (1024 * 1024)))
    except (ValueError, OSError, AttributeError):
        pass
    return 8192


def detect_cgroup_resources(cgroup_root: Path | None = None) -> tuple[int, int]:
    """Derive safe (cpu_cores, memory_mb) from cgroup v2/v1 bounded by host hardware."""
    host_cpus = max(1, os.cpu_count() or 1)
    host_mem_mb = _host_memory_mb()
    root = Path("/sys/fs/cgroup") if cgroup_root is None else Path(cgroup_root)

    derived_cpus = host_cpus
    derived_mem_mb = host_mem_mb

    cpu_max = root / "cpu.max"
    if cpu_max.is_file():
        parts = cpu_max.read_text(encoding="utf-8").strip().split()
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            period = max(1, int(parts[1]))
            derived_cpus = max(1, min(host_cpus, int(int(parts[0]) // period) or 1))
    else:
        quota_file = root / "cpu" / "cpu.cfs_quota_us"
        period_file = root / "cpu" / "cpu.cfs_period_us"
        if quota_file.is_file() and period_file.is_file():
            raw_quota = int(quota_file.read_text(encoding="utf-8").strip())
            raw_period = int(period_file.read_text(encoding="utf-8").strip())
            if raw_quota > 0 and raw_period > 0:
                derived_cpus = max(1, min(host_cpus, int(raw_quota // raw_period) or 1))

    mem_v2 = root / "memory.max"
    if mem_v2.is_file():
        raw_mem = mem_v2.read_text(encoding="utf-8").strip()
        if raw_mem.isdigit():
            derived_mem_mb = max(256, min(host_mem_mb, int(int(raw_mem) // (1024 * 1024))))
    else:
        mem_v1 = root / "memory" / "memory.limit_in_bytes"
        if mem_v1.is_file():
            raw_mem = mem_v1.read_text(encoding="utf-8").strip()
            if raw_mem.isdigit():
                val_mb = int(int(raw_mem) // (1024 * 1024))
                if 0 < val_mb < host_mem_mb:
                    derived_mem_mb = max(256, val_mb)

    return derived_cpus, derived_mem_mb


@dataclass(frozen=True)
class ResolvedSchedulingConfig:
    """Normalized internal scheduling config derived from zero/intent/expert input."""

    tier: Literal["zero_config", "intent", "expert"]
    search_frontier: int
    model_worker_limit: int
    model_target_limit: int
    model_aimd_enabled: bool
    compute_slots: int
    compute_cpu_cores: int
    compute_memory_mb: int
    exclusive_devices: tuple[str, ...] | None
    clock_budget: ClockBudget
    max_staleness: int = 2
    explicit_clock_budget: bool = False
    model_base_backoff_sec: float = 0.5
    model_max_backoff_sec: float = 30.0


def _pos_int(value: object, name: str) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"{name} must be a positive integer, got {value!r}")
    return value


def _pos_float(value: object, name: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a positive finite number, got {value!r}")
    return float(value)


def _mapping_section(
    parent: Mapping[str, object],
    key: str,
    allowed_keys: set[str],
    prefix: str,
) -> Mapping[str, object]:
    raw = parent.get(key)
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError(f"{prefix}.{key} must be a mapping")
    unknown = set(raw) - allowed_keys
    if unknown:
        names = ", ".join(sorted(str(k) for k in unknown))
        raise ValueError(f"Unknown {prefix}.{key} field(s): {names}")
    return raw


def _resolve_devices(raw_devices: object) -> tuple[str, ...] | None:
    if raw_devices is None:
        return None
    if isinstance(raw_devices, (list, tuple)):
        if not raw_devices:
            raise ValueError("devices cannot be empty when specified")
        return tuple(str(item) for item in raw_devices)
    raise ValueError("devices must be a sequence of device IDs")


def _resolve_clock_budget(raw_budget: object) -> ClockBudget:
    if raw_budget is None:
        return ClockBudget(wall_timeout_sec=1800.0, working_timeout_sec=600.0)
    if not isinstance(raw_budget, Mapping):
        raise ValueError("clock_budget must be a mapping")
    allowed_budget = {"wall_timeout_sec", "working_timeout_sec", "acquire_timeout_sec", "teardown_timeout_sec"}
    unknown = set(raw_budget) - allowed_budget
    if unknown:
        names = ", ".join(sorted(str(k) for k in unknown))
        raise ValueError(f"Unknown clock_budget field(s): {names}")
    wall = _pos_float(raw_budget.get("wall_timeout_sec", 1800.0), "clock_budget.wall_timeout_sec")
    working_raw = raw_budget.get("working_timeout_sec", 600.0)
    working = None if working_raw is None else _pos_float(working_raw, "clock_budget.working_timeout_sec")
    acquire = _pos_float(raw_budget.get("acquire_timeout_sec", 120.0), "clock_budget.acquire_timeout_sec")
    teardown = _pos_float(raw_budget.get("teardown_timeout_sec", 30.0), "clock_budget.teardown_timeout_sec")
    return ClockBudget(
        wall_timeout_sec=wall,
        working_timeout_sec=working,
        acquire_timeout_sec=acquire,
        teardown_timeout_sec=teardown,
    )


def resolve_scheduling_config(
    raw: Mapping[str, object] | None = None,
    *,
    cgroup_cpus: int | None = None,
    cgroup_memory_mb: int | None = None,
) -> ResolvedSchedulingConfig:
    """Resolve Tier-1 (zero), Tier-2 (parallelism/profile), or Tier-3 (expert) config."""
    detected_cpus, detected_mem = detect_cgroup_resources()
    cpus = detected_cpus if cgroup_cpus is None else max(1, int(cgroup_cpus))
    mem_mb = detected_mem if cgroup_memory_mb is None else max(256, int(cgroup_memory_mb))
    safe_compute_ceiling = max(1, min(cpus, max(1, mem_mb // 512)))

    if raw is None or not raw:
        default_slots = max(1, min(safe_compute_ceiling, 4))
        return ResolvedSchedulingConfig(
            tier="zero_config",
            search_frontier=max(1, default_slots),
            model_worker_limit=max(2, default_slots),
            model_target_limit=max(4, default_slots * 2),
            model_aimd_enabled=True,
            compute_slots=default_slots,
            compute_cpu_cores=max(1, cpus // default_slots),
            compute_memory_mb=max(256, mem_mb // default_slots),
            exclusive_devices=None,
            clock_budget=_resolve_clock_budget(None),
            max_staleness=2,
        )

    allowed_top = {"parallelism", "profile", "devices", "quotas", "max_staleness", "clock_budget"}
    unknown = set(raw) - allowed_top
    if unknown:
        raise ValueError(f"Unknown scheduling field(s): {', '.join(sorted(unknown))}")

    clock_budget = _resolve_clock_budget(raw.get("clock_budget"))
    max_staleness = raw.get("max_staleness", 2)
    if type(max_staleness) is not int or max_staleness < 0:
        raise ValueError("max_staleness must be a nonnegative integer")

    has_intent = "parallelism" in raw or "profile" in raw
    if has_intent or "quotas" not in raw:
        profile = raw.get("profile", "balanced")
        if profile not in PROFILES:
            raise ValueError(f"Unknown scheduling profile: {profile!r}")
        factor = PROFILES[str(profile)]

        if "parallelism" in raw:
            requested = _pos_int(raw["parallelism"], "parallelism")
            scaled = max(1, int(math.ceil(requested * factor)))
        else:
            scaled = max(1, int(math.floor(safe_compute_ceiling * factor)))
        base_compute_slots = max(1, min(scaled, safe_compute_ceiling))
        base_devices = _resolve_devices(raw.get("devices"))
        if base_devices is not None:
            base_compute_slots = min(base_compute_slots, len(base_devices))
        base_frontier = max(1, scaled)
        base_worker_limit = max(2, scaled)
        base_target_limit = max(4, scaled * 2)
    else:
        base_frontier = safe_compute_ceiling
        base_worker_limit = 4
        base_target_limit = 8
        base_compute_slots = safe_compute_ceiling
        base_devices = _resolve_devices(raw.get("devices"))

    if "quotas" in raw:
        quotas = raw["quotas"]
        if not isinstance(quotas, Mapping):
            raise ValueError("scheduling.quotas must be a mapping")
        unknown_dims = set(quotas) - {"search", "model", "compute", "exclusive"}
        if unknown_dims:
            raise ValueError(f"Unknown quotas dimension(s): {', '.join(sorted(unknown_dims))}")
        search_cfg = _mapping_section(quotas, "search", {"frontier"}, "quotas")
        model_cfg = _mapping_section(
            quotas,
            "model",
            {"worker_limit", "target_limit", "aimd_enabled", "base_backoff_sec", "max_backoff_sec"},
            "quotas",
        )
        compute_cfg = _mapping_section(quotas, "compute", {"slots", "cpu_cores", "memory_mb"}, "quotas")
        exclusive_cfg = _mapping_section(quotas, "exclusive", {"devices"}, "quotas")

        frontier = _pos_int(search_cfg.get("frontier", base_frontier), "quotas.search.frontier")
        worker_limit = _pos_int(model_cfg.get("worker_limit", base_worker_limit), "quotas.model.worker_limit")
        target_limit = _pos_int(model_cfg.get("target_limit", base_target_limit), "quotas.model.target_limit")
        aimd_raw = model_cfg.get("aimd_enabled", True)
        if not isinstance(aimd_raw, bool):
            raise ValueError(f"quotas.model.aimd_enabled must be a boolean, got {aimd_raw!r}")
        base_backoff_sec = _pos_float(model_cfg.get("base_backoff_sec", 0.5), "quotas.model.base_backoff_sec")
        max_backoff_sec = _pos_float(model_cfg.get("max_backoff_sec", 30.0), "quotas.model.max_backoff_sec")
        if max_backoff_sec < base_backoff_sec:
            raise ValueError("quotas.model.max_backoff_sec must be >= quotas.model.base_backoff_sec")
        compute_slots = _pos_int(compute_cfg.get("slots", base_compute_slots), "quotas.compute.slots")
        default_cpu = max(1, cpus // min(compute_slots, cpus))
        cpu_cores = _pos_int(compute_cfg.get("cpu_cores", default_cpu), "quotas.compute.cpu_cores")
        default_mem = max(256, mem_mb // compute_slots)
        memory_mb = _pos_int(compute_cfg.get("memory_mb", default_mem), "quotas.compute.memory_mb")
        devices = _resolve_devices(exclusive_cfg["devices"]) if "devices" in exclusive_cfg else base_devices
        return ResolvedSchedulingConfig(
            tier="expert",
            search_frontier=frontier,
            model_worker_limit=worker_limit,
            model_target_limit=target_limit,
            model_aimd_enabled=aimd_raw,
            compute_slots=compute_slots,
            compute_cpu_cores=cpu_cores,
            compute_memory_mb=memory_mb,
            exclusive_devices=devices,
            clock_budget=clock_budget,
            max_staleness=max_staleness,
            explicit_clock_budget="clock_budget" in raw,
            model_base_backoff_sec=base_backoff_sec,
            model_max_backoff_sec=max_backoff_sec,
        )

    return ResolvedSchedulingConfig(
        tier="intent",
        search_frontier=base_frontier,
        model_worker_limit=base_worker_limit,
        model_target_limit=base_target_limit,
        model_aimd_enabled=True,
        compute_slots=base_compute_slots,
        compute_cpu_cores=max(1, cpus // min(base_compute_slots, cpus)),
        compute_memory_mb=max(256, mem_mb // base_compute_slots),
        exclusive_devices=base_devices,
        clock_budget=clock_budget,
        max_staleness=max_staleness,
        explicit_clock_budget="clock_budget" in raw,
    )
