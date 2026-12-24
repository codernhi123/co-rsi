# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pluggable agent transport implementations (ACP and command)."""

from __future__ import annotations

from typing import Literal

from corsi.harness.transport.acp import ACPSession, ACPTransport
from corsi.harness.transport.base import (
    AgentTransport,
    MeteringMode,
    SessionMode,
    SpawnSpec,
    TransportSession,
    build_workspace_sync_header,
    validate_metering_preflight,
)
from corsi.harness.transport.command import CommandSession, CommandTransport
from corsi.harness.transport.specs import build_acp_spawn_spec


def create_transport(
    kind: Literal["acp", "command"] = "acp",
    *,
    session_mode: SessionMode = "stateless",
    max_turns: int | None = None,
    inherit_env: bool = False,
) -> AgentTransport:
    """Instantiate an AgentTransport implementation by kind."""
    if kind == "acp":
        return ACPTransport(session_mode=session_mode, max_turns=max_turns, inherit_env=inherit_env)
    if kind == "command":
        return CommandTransport()
    raise ValueError(f"Unsupported transport kind: {kind!r}")


__all__ = [
    "ACPSession",
    "ACPTransport",
    "AgentTransport",
    "CommandSession",
    "CommandTransport",
    "MeteringMode",
    "SessionMode",
    "SpawnSpec",
    "TransportSession",
    "build_acp_spawn_spec",
    "build_workspace_sync_header",
    "create_transport",
    "validate_metering_preflight",
]
