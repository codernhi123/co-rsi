# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Identify a settled DSH startup timeout before model dispatch."""

import re

_VERSION_TIMEOUT = re.compile(
    r"Command '\['[^']*/deepseek-harness-sdk-runtime-linux-(?:x64|arm64)', '--version'\]' "
    r"timed out after [0-9]+(?:\.[0-9]+)? seconds"
)


def dsh_version_probe_timed_out(error, trace):
    if not isinstance(error, str) or not _VERSION_TIMEOUT.fullmatch(error):
        return False
    gateways = [row for row in trace if row.get("type") == "trusted_model_gateway"]
    containers = [row for row in trace if row.get("type") == "task_container"]
    return (
        bool(gateways)
        and all(row.get("records") == [] and row.get("violations") == [] for row in gateways)
        and bool(containers)
        and all(row.get("removed") is True for row in containers)
        and not any(row.get("type") in ("model_usage", "runtime_identity") for row in trace)
    )


def workspace_retry(error, trace, *, usage_complete):
    """Retry a settled DSH version probe before the first model dispatch."""
    return dsh_version_probe_timed_out(error, trace)
