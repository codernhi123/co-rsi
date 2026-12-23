# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ExecutionDriver SPI, ExecutionHandle, lifecycle, retry policy, and scheduling config primitives."""

from __future__ import annotations

from .config_mapping import (
    PROFILES,
    ResolvedSchedulingConfig,
    detect_cgroup_resources,
    resolve_scheduling_config,
)
from .driver import (
    DriverType,
    ExecutionDriver,
    ExecutionHandle,
    inject_p2_reservation_env,
)
from .lifecycle import (
    TERMINAL_STAGES,
    ClockBudget,
    DualClock,
    ExecutionLifecycle,
    ExecutionStage,
    RunningSubstate,
    TeardownSubstate,
    WaitReason,
)
from .retry_policy import (
    DEFAULT_RETRY_EXCLUDE_KINDS,
    DEFAULT_RETRY_EXCLUDE_PHRASES,
    TRANSIENT_HTTP_CODES,
    CancelToken,
    DeterministicFailureError,
    InfeasibleRequestError,
    RetryDecision,
    RetryPolicy,
)

__all__ = [
    "CancelToken",
    "ClockBudget",
    "DEFAULT_RETRY_EXCLUDE_KINDS",
    "DEFAULT_RETRY_EXCLUDE_PHRASES",
    "DeterministicFailureError",
    "DriverType",
    "DualClock",
    "ExecutionDriver",
    "ExecutionHandle",
    "ExecutionLifecycle",
    "ExecutionStage",
    "InfeasibleRequestError",
    "PROFILES",
    "ResolvedSchedulingConfig",
    "RetryDecision",
    "RetryPolicy",
    "RunningSubstate",
    "TERMINAL_STAGES",
    "TRANSIENT_HTTP_CODES",
    "TeardownSubstate",
    "WaitReason",
    "detect_cgroup_resources",
    "inject_p2_reservation_env",
    "resolve_scheduling_config",
]
