# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Zero-dependency contracts for ACP transport, streaming events, and permissions."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Protocol


class ToolSideEffect(StrEnum):
    """Side-effect classification used by policy pipelines and confirmation gates."""

    READ_ONLY = "read_only"
    WRITE_CONFIG = "write_config"
    EXECUTE_RUN = "execute_run"
    UNKNOWN = "unknown"


class StdioStream(Protocol):
    """Unified bidirectional NDJSON byte stream for subprocesses and sandboxes."""

    async def write_line(self, line: bytes) -> None:
        ...

    async def read_line(self) -> bytes | None:
        ...

    async def close(self) -> None:
        ...


@dataclass(frozen=True)
class McpServerSpec:
    """MCP server configuration injected into an ACP session via session/new."""

    name: str
    transport: Literal["stdio", "sandbox_pipe", "http"] = "stdio"
    command: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    host_handler: Any | None = None
    url: str | None = None

    def to_acp_dict(self) -> dict[str, Any]:
        """Serialize into the ACP session/new mcpServers entry payload."""
        env_list = [{"name": key, "value": value} for key, value in sorted(self.env.items())]
        if self.transport == "http":
            return {"type": "http", "name": self.name, "url": self.url or "", "headers": []}
        command_bin = self.command[0] if self.command else ""
        args = list(self.command[1:]) if len(self.command) > 1 else []
        return {"name": self.name, "command": command_bin, "args": args, "env": env_list}


@dataclass(frozen=True)
class AgentEvent:
    """Normalized streaming event emitted by ACP or SDK agent transports."""

    kind: Literal["thought", "plan", "tool_call", "tool_result", "message", "warning", "status", "usage"]
    payload: Mapping[str, Any]
    timestamp: float
    step_id: str | None = None


@dataclass(frozen=True)
class TurnResult:
    """Completed result of a single agent turn."""

    output_text: str
    stop_reason: Literal["end_turn", "max_turns", "cancelled", "error"]
    events: tuple[AgentEvent, ...] = ()
    reported_usage: Mapping[str, int] | None = None


class TransportInterruptedError(RuntimeError):
    """Raised when timeout, OOM, or unexpected disconnect cuts a turn short."""

    def __init__(
        self,
        message: str,
        *,
        partial_events: tuple[AgentEvent, ...] = (),
        timed_out: bool = False,
    ) -> None:
        super().__init__(message)
        self.partial_events = partial_events
        self.timed_out = bool(timed_out)


class ProtocolHandshakeError(RuntimeError):
    """Raised when ACP initialize fails or peer emits no valid JSON-RPC frames."""


@dataclass(frozen=True)
class PermissionRequest:
    """Normalized permission request received from an ACP server."""

    session_id: str
    request_id: str | int
    tool_name: str
    arguments: Mapping[str, Any] = field(default_factory=dict)
    side_effect: ToolSideEffect = ToolSideEffect.UNKNOWN
    raw_params: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PermissionDecision:
    """Structured decision returned for session/request_permission."""

    outcome: Literal["selected", "cancelled"]
    option_id: str | None = None
    reason: str | None = None

    def to_acp_result(self) -> dict[str, Any]:
        """Serialize into the ACP session/request_permission response payload."""
        if self.outcome == "cancelled":
            payload: dict[str, Any] = {"outcome": "cancelled"}
            if self.reason:
                payload["reason"] = self.reason
            return {"outcome": payload}
        return {"outcome": {"outcome": "selected", "optionId": self.option_id or "allow_once"}}


class PermissionHandler(Protocol):
    """Async policy callback deciding ACP session/request_permission requests."""

    async def decide(self, request: PermissionRequest) -> PermissionDecision:
        ...


@dataclass(frozen=True)
class SpawnSpec:
    """Pre-launch static configuration for an agent process."""

    command: tuple[str, ...]
    env: Mapping[str, str] = field(default_factory=dict)
    cwd: Path | None = None


class TransportSession(Protocol):
    """Stateful session returned by AgentTransport.open_session."""

    @property
    def session_id(self) -> str:
        ...

    async def prompt(
        self,
        text: str,
        *,
        on_event: Callable[[AgentEvent], None] | None = None,
    ) -> TurnResult:
        ...

    async def cancel(self, *, grace_timeout_sec: float = 3.0) -> None:
        ...

    async def close(self) -> None:
        ...


class AgentTransport(Protocol):
    """Pluggable transport interface decoupled from vendor CLI wrappers."""

    async def open_session(
        self,
        spawn_spec: SpawnSpec,
        *,
        cwd: Path,
        sandbox: Any | None = None,
        mcp_servers: Sequence[McpServerSpec] = (),
        permission_handler: PermissionHandler,
        wire_log_path: Path | None = None,
        resume_session_id: str | None = None,
    ) -> TransportSession:
        ...
