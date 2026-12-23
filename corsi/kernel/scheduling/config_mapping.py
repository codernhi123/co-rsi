# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Kernel quota scope construction over substrate scheduling configuration."""

from __future__ import annotations

from typing import TYPE_CHECKING

from corsi.substrate.execution.config_mapping import (
    PROFILES,
    ResolvedSchedulingConfig,
    detect_cgroup_resources,
    resolve_scheduling_config,
)

from .quotas import (
    ComputeSandboxPool,
    ExclusiveResourceQuota,
    ModelEndpointPool,
    RunQuotaScope,
    SearchFrontierQuota,
)

if TYPE_CHECKING:
    from corsi.substrate.leasing.lease_manager import SqliteResourceLeaseManager
    from corsi.substrate.leasing.probe_spi import ResourceProbe


def build_run_quota_scope(
    run_id: str,
    config: ResolvedSchedulingConfig,
    *,
    lease_manager: SqliteResourceLeaseManager | None = None,
    probes: dict[str, ResourceProbe] | None = None,
) -> RunQuotaScope:
    """Construct a run-isolated RunQuotaScope from a ResolvedSchedulingConfig."""
    exclusive = None
    if config.exclusive_devices is not None or lease_manager is not None or probes:
        exclusive = ExclusiveResourceQuota(
            lease_manager=lease_manager,
            probes=probes,
            allowed_ids=config.exclusive_devices,
        )
    return RunQuotaScope(
        run_id=run_id,
        search=SearchFrontierQuota(config.search_frontier),
        model=ModelEndpointPool(
            default_worker_limit=config.model_worker_limit,
            default_target_limit=config.model_target_limit,
            aimd_enabled=config.model_aimd_enabled,
            base_backoff_sec=config.model_base_backoff_sec,
            max_backoff_sec=config.model_max_backoff_sec,
        ),
        compute=ComputeSandboxPool(
            max_slots=config.compute_slots,
            cpu_quota_cores=config.compute_cpu_cores,
            memory_limit_mb=config.compute_memory_mb,
        ),
        exclusive=exclusive,
    )


__all__ = [
    "PROFILES",
    "ResolvedSchedulingConfig",
    "build_run_quota_scope",
    "detect_cgroup_resources",
    "resolve_scheduling_config",
]
