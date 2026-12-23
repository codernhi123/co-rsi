# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Sandbox backend protocol exports and unified fail-closed backend resolver."""

from __future__ import annotations

from .bwrap_linux import build_bwrap_argv, build_bwrap_egress_bridge_argv
from .protocol import (
    ISOLATION_RANK,
    BackendCapabilities,
    BackendCapacity,
    CapacityProbeCapable,
    ExecResult,
    ExecutionRecord,
    ExecutionRole,
    ExecutionState,
    ImageBuildCapable,
    IsolationLevel,
    MountSpec,
    NetworkMode,
    SandboxBackend,
    SandboxSpec,
    SandboxUnavailableError,
    SnapshotCapable,
    VaultReachability,
    cpu_quota_env,
    sanitize_copy_out_tar,
)
from .registry import (
    BACKEND_ENTRY_POINT_GROUP,
    BackendRegistry,
    create_backend,
    get_backend_registry,
    isolation_level_for_backend,
)
from .remote_broker import RemoteBrokerBackend

__all__ = [
    "BACKEND_ENTRY_POINT_GROUP",
    "ISOLATION_RANK",
    "BackendCapabilities",
    "BackendCapacity",
    "BackendRegistry",
    "CapacityProbeCapable",
    "ExecResult",
    "ExecutionRecord",
    "ExecutionRole",
    "ExecutionState",
    "ImageBuildCapable",
    "IsolationLevel",
    "MountSpec",
    "NetworkMode",
    "RemoteBrokerBackend",
    "SandboxBackend",
    "SandboxSpec",
    "SandboxUnavailableError",
    "SnapshotCapable",
    "VaultReachability",
    "build_bwrap_argv",
    "build_bwrap_egress_bridge_argv",
    "cpu_quota_env",
    "create_backend",
    "get_backend_registry",
    "isolation_level_for_backend",
    "resolve_backend",
    "sanitize_copy_out_tar",
]


def resolve_backend(
    isolation_level: IsolationLevel,
    *,
    platform: str | None = None,
    engine=None,
) -> SandboxBackend:
    """Resolve an explicit SandboxBackend via BackendRegistry without silent downgrade."""
    if isolation_level == "os_light":
        return create_backend("os_light", platform=platform)
    if isolation_level in ("runc", "runsc"):
        return create_backend("docker", engine=engine, default_level=isolation_level)
    raise SandboxUnavailableError(
        f"Isolation level {isolation_level!r} requires an external optional plugin and has no implicit fallback"
    )
