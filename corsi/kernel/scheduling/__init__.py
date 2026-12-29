# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Kernel scheduling package: coordinator, 4-D quotas, dual clocks, and retry policy."""

from __future__ import annotations

from corsi.substrate.execution.lifecycle import (
    TERMINAL_STAGES,
    ClockBudget,
    DualClock,
    ExecutionLifecycle,
    ExecutionStage,
    RunningSubstate,
    TeardownSubstate,
    WaitReason,
)
from corsi.substrate.execution.retry_policy import (
    DEFAULT_RETRY_EXCLUDE_KINDS,
    TRANSIENT_HTTP_CODES,
    CancelToken,
    DeterministicFailureError,
    InfeasibleRequestError,
    RetryDecision,
    RetryPolicy,
)

from .config_mapping import (
    ResolvedSchedulingConfig,
    build_run_quota_scope,
    detect_cgroup_resources,
    resolve_scheduling_config,
)
from .coordinator import CallBatch, CallHandle, Coordinator, ExecutionRequest
from .quotas import (
    ComputeSandboxPool,
    ExclusiveResourceQuota,
    ModelEndpointPool,
    RunQuotaScope,
    SearchFrontierQuota,
)
from .stream import WorkStream

__all__ = [
    "CallBatch",
    "CallHandle",
    "CancelToken",
    "ClockBudget",
    "ComputeSandboxPool",
    "Coordinator",
    "DEFAULT_RETRY_EXCLUDE_KINDS",
    "DeterministicFailureError",
    "DualClock",
    "ExclusiveResourceQuota",
    "ExecutionLifecycle",
    "ExecutionRequest",
    "ExecutionStage",
    "InfeasibleRequestError",
    "ModelEndpointPool",
    "ResolvedSchedulingConfig",
    "RetryDecision",
    "RetryPolicy",
    "RunQuotaScope",
    "RunningSubstate",
    "SearchFrontierQuota",
    "TERMINAL_STAGES",
    "TRANSIENT_HTTP_CODES",
    "TeardownSubstate",
    "WaitReason",
    "WorkStream",
    "build_run_quota_scope",
    "detect_cgroup_resources",
    "resolve_scheduling_config",
]
