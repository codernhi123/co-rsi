# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ACPTransport implementation with anti-escape defaults, dual-pipe MCP, and session modes."""

from __future__ import annotations

import shutil
import uuid
from collections.abc import Callable, Sequence
from contextvars import copy_context
from pathlib import Path
from typing import Any

from corsi.contracts.acp import (
    AgentEvent,
    McpServerSpec,
    PermissionHandler,
    SpawnSpec,
    TurnResult,
)
from corsi.harness.transport.base import SessionMode, build_workspace_sync_header
from corsi.substrate.acp import ACPClient, SubprocessStdioStream
from corsi.substrate.sandbox.mcp_relay import STANDALONE_FIFO_RELAY_SCRIPT, HostMcpPipeBridge
from corsi.substrate.telemetry.runtime_logging import emit


def _observe_tool(event: AgentEvent) -> None:
    """Publish lifecycle signals only. Tool titles, arguments and results may contain user data."""
    if event.kind == "tool_call":
        category = event.payload.get("kind")
        if category in ("read", "edit", "delete", "move", "search", "execute", "think", "fetch"):
            emit("agent_tool_started", tool_kind=category)
        else:
            emit("agent_tool_started")
    status = event.payload.get("status")
    if status in ("completed", "failed"):
        emit(f"agent_tool_{status}")


class ACPSession:
    """Stateful TransportSession wrapping ACPClient with continuous-mode safety tracking."""

    def __init__(
        self,
        client: ACPClient,
        session_id: str,
        *,
        bridges: Sequence[HostMcpPipeBridge] = (),
        session_mode: SessionMode = "stateless",
        max_turns: int | None = None,
    ) -> None:
        self._client = client
        self._session_id = session_id
        self._bridges = list(bridges)
        self.session_mode: SessionMode = session_mode
        self._max_turns = max_turns
        self.safe_to_resume: bool = True

    @property
    def session_id(self) -> str:
        return self._session_id

    async def prompt(
        self,
        text: str,
        *,
        on_event: Callable[[AgentEvent], None] | None = None,
        timeout_sec: float | None = None,
        sync_state: tuple[str, bool, Sequence[str]] | None = None,
    ) -> TurnResult:
        """Send one prompt, optionally injecting a workspace sync header in continuous mode."""
        if not self.safe_to_resume:
            raise RuntimeError(
                f"ACP session {self._session_id} is marked safe_to_resume=False; open a fresh session"
            )
        effective_text = text
        if self.session_mode == "continuous" and sync_state is not None:
            parent_snapshot_id, previous_accepted, changed_files = sync_state
            effective_text = (
                build_workspace_sync_header(
                    parent_snapshot_id=parent_snapshot_id,
                    previous_accepted=previous_accepted,
                    changed_files=changed_files,
                )
                + text
            )
        # The ACP reader task can outlive a turn and its run event scope.
        context = copy_context()

        def forward(event: AgentEvent) -> None:
            if event.kind in ("tool_call", "tool_result"):
                context.run(_observe_tool, event)
            if on_event is not None:
                on_event(event)

        try:
            turn = await self._client.prompt(
                self._session_id,
                effective_text,
                on_event=forward,
                max_turns=self._max_turns,
                timeout_sec=timeout_sec,
            )
        except BaseException:
            self.safe_to_resume = False
            raise
        if self._client.force_closed or turn.stop_reason in ("cancelled", "error"):
            self.safe_to_resume = False
        return turn

    async def cancel(self, *, grace_timeout_sec: float = 3.0) -> None:
        """Cancel the active turn and mark the session unsafe for blind resumption."""
        self.safe_to_resume = False
        await self._client.cancel(self._session_id, grace_timeout_sec=grace_timeout_sec)

    async def close(self) -> None:
        """Close any attached host MCP pipe bridges and the underlying ACP client."""
        for bridge in self._bridges:
            await bridge.close()
        self._bridges.clear()
        await self._client.close()


class ACPTransport:
    """AgentTransport driving CLI/sandboxed agents over standard ACP JSON-RPC 2.0.

    Always initializes with empty ``clientCapabilities: {}`` in evolution mode
    so sandboxed agents cannot call host ``fs/*`` or ``terminal/*`` callbacks.
    """

    def __init__(
        self,
        *,
        session_mode: SessionMode = "stateless",
        max_turns: int | None = None,
        inherit_env: bool = False,
    ) -> None:
        self.session_mode: SessionMode = session_mode
        self.max_turns = max_turns
        self.inherit_env = inherit_env

    async def open_session(
        self,
        spawn_spec: SpawnSpec,
        *,
        cwd: Path,
        sandbox: tuple[Any, str] | None = None,
        mcp_servers: Sequence[McpServerSpec] = (),
        permission_handler: PermissionHandler,
        wire_log_path: Path | None = None,
        resume_session_id: str | None = None,
        previous_safe_to_resume: bool = True,
        repository_mode: str | None = None,
    ) -> ACPSession:
        """Open a host or sandboxed ACP session with optional dual-pipe MCP bridges."""
        bridges: list[HostMcpPipeBridge] = []
        resolved_mcp_specs: list[McpServerSpec] = []

        stream: Any = None
        client: ACPClient | None = None
        try:
            if sandbox is not None:
                backend, handle_id = sandbox
                stream = await backend.open_stdio(handle_id, spawn_spec.command, env=spawn_spec.env)
                for spec in mcp_servers:
                    if spec.transport == "sandbox_pipe" and spec.host_handler is not None:
                        fifo_dir = Path(cwd) / f".corsi_mcp_relay_{uuid.uuid4().hex[:10]}"
                        py_bin = spec.command[0] if spec.command else "python3"
                        serve_cmd = (py_bin, "-c", STANDALONE_FIFO_RELAY_SCRIPT, "serve-fifo", str(fifo_dir))
                        connect_cmd = (py_bin, "-c", STANDALONE_FIFO_RELAY_SCRIPT, "connect-fifo", str(fifo_dir))
                        pipe_stream = await backend.open_stdio(handle_id, serve_cmd, env=spec.env)
                        caps_fn = getattr(backend, "capabilities", None)
                        caps = caps_fn() if callable(caps_fn) else None
                        backend_type = str(getattr(caps, "backend_type", "")) if caps is not None else ""
                        is_docker = backend_type.startswith("docker")
                        on_close = None if is_docker else (lambda p=fifo_dir: shutil.rmtree(p, ignore_errors=True))
                        bridge = HostMcpPipeBridge(
                            pipe_stream,
                            spec.host_handler,
                            on_close=on_close,
                        )
                        bridge.start()
                        bridges.append(bridge)
                        resolved_mcp_specs.append(
                            McpServerSpec(name=spec.name, transport="stdio", command=connect_cmd, env=dict(spec.env))
                        )
                    else:
                        resolved_mcp_specs.append(spec)
            else:
                for spec in mcp_servers:
                    if spec.transport == "sandbox_pipe":
                        raise ValueError("McpServerSpec transport='sandbox_pipe' requires a sandbox handle")
                    resolved_mcp_specs.append(spec)
                stream = await SubprocessStdioStream.spawn(spawn_spec, cwd=cwd, inherit_env=self.inherit_env)

            client = ACPClient(
                stream,
                permission_handler=permission_handler,
                wire_log_path=wire_log_path,
                client_capabilities={},
                repository=cwd if repository_mode and sandbox is None else None,
            )
            await client.initialize()
            should_resume = (
                self.session_mode == "continuous"
                and resume_session_id is not None
                and previous_safe_to_resume
                and bool(client.agent_capabilities.get("loadSession"))
            )
            if should_resume and resume_session_id is not None:
                session_id = await client.load_session(resume_session_id, cwd, mcp_servers=resolved_mcp_specs)
            else:
                session_id = await client.new_session(
                    cwd, mcp_servers=resolved_mcp_specs, **({"mode": repository_mode} if repository_mode else {})
                )
        except BaseException:
            for bridge in bridges:
                await bridge.close()
            if client is not None:
                await client.close()
            elif stream is not None:
                await stream.close()
            raise
        return ACPSession(
            client,
            session_id,
            bridges=bridges,
            session_mode=self.session_mode,
            max_turns=self.max_turns,
        )
