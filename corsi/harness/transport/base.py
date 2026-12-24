# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared AgentTransport types, metering preflight, and continuous workspace sync helpers."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

from corsi.contracts.acp import AgentTransport, SpawnSpec, TransportSession

SessionMode = Literal["stateless", "continuous"]
MeteringMode = Literal["gateway", "external", "none"]


def validate_metering_preflight(
    *,
    metering: MeteringMode,
    capture_rl_trajectories: bool = False,
    requires_usage: bool = False,
) -> None:
    """Block RL trajectory capture or exact-usage experiments when not routed through the gateway."""
    if metering == "gateway":
        return
    if capture_rl_trajectories:
        raise ValueError(
            f"capture_rl_trajectories=True requires metering='gateway', got {metering!r}"
        )
    if requires_usage:
        raise ValueError(
            f"requires_usage=True requires metering='gateway', got {metering!r}"
        )


def build_workspace_sync_header(
    *,
    parent_snapshot_id: str,
    previous_accepted: bool,
    changed_files: Sequence[str],
) -> str:
    """Build the workspace baseline sync prompt prefix for continuous Worker sessions."""
    status = "accepted" if previous_accepted else "rejected/reverted"
    files_line = ", ".join(changed_files) if changed_files else "(none)"
    return (
        "[WORKSPACE_SYNC]\n"
        f"parent_snapshot_id: {parent_snapshot_id}\n"
        f"previous_candidate: {status}\n"
        f"changed_files: {files_line}\n"
        "Re-read changed files before editing; do not rely on stale line numbers from earlier turns.\n"
        "[/WORKSPACE_SYNC]\n\n"
    )


__all__ = [
    "AgentTransport",
    "MeteringMode",
    "SessionMode",
    "SpawnSpec",
    "TransportSession",
    "build_workspace_sync_header",
    "validate_metering_preflight",
]
