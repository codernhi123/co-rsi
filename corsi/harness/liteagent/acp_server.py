# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Thin ACP server wrapping the zero-openjiuwen LiteAgentCore and McpToolBridge."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from corsi.harness.liteagent.core import LiteAgentCore, LiteAgentCoreConfig
from corsi.harness.liteagent.mcp_client import McpToolBridge
from corsi.substrate.acp.server import ACPServer, EmitUpdateFn, RequestPermissionFn

_EXECUTE_RUN_FALLBACK_TOOLS = frozenset({"run_prepare", "run_start", "run_stop", "run_resume"})


def _load_candidate_system_prompt(candidate_dir: str | None) -> str | None:
    if not candidate_dir:
        return None
    root = Path(candidate_dir).resolve()
    if not root.is_dir():
        return None
    with contextlib.suppress(Exception):
        from corsi.harness.liteagent.resources.runtime import workspace

        bundle = workspace.load(root)
        if bundle.system_prompt and bundle.system_prompt.strip():
            return bundle.system_prompt
    fallback = root / "prompts" / "system.md"
    if fallback.is_file():
        return fallback.read_text(encoding="utf-8")
    return None


@dataclass
class _LiteAgentSession:
    session_id: str
    cwd: str
    bridge: McpToolBridge
    messages: list[dict[str, Any]] = field(default_factory=list)
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)


class LiteAgentAcpBackend:
    """AgentSessionBackend backed by LiteAgentCore and stdio MCP tool servers."""

    def __init__(self, core: LiteAgentCore, *, ask_permission_for_writes: bool = False) -> None:
        self._core = core
        self._ask_permission_for_writes = ask_permission_for_writes
        self._sessions: dict[str, _LiteAgentSession] = {}

    async def new_session(self, cwd: str, mcp_servers: list[dict[str, Any]]) -> str:
        session_id = f"lite-{uuid.uuid4().hex[:12]}"
        bridge = McpToolBridge()
        await bridge.connect_servers(mcp_servers, cwd=cwd if cwd and cwd != "." else None)
        self._sessions[session_id] = _LiteAgentSession(session_id=session_id, cwd=cwd, bridge=bridge)
        return session_id

    async def load_session(self, session_id, cwd, mcp_servers, *, history=None):
        """Only restore a host-projected transcript. Never open a client-supplied history path."""
        if not re.fullmatch(r"lite-[a-f0-9]{12,32}", session_id) or session_id in self._sessions:
            raise ValueError("Invalid or active LiteAgent session")
        if not isinstance(history, list) or not 1 <= len(history) <= 40:
            raise ValueError("Expected a bounded transcript")
        messages = []
        for item in history:
            if not isinstance(item, dict) or item.get("role") not in ("user", "assistant"):
                raise ValueError("Invalid transcript role")
            content = item.get("content")
            if not isinstance(content, str) or len(content) > 4000:
                raise ValueError("Invalid transcript content")
            messages.append({"role": item["role"], "content": content})
        bridge = McpToolBridge()
        await bridge.connect_servers(mcp_servers, cwd=cwd if cwd and cwd != "." else None)
        self._sessions[session_id] = _LiteAgentSession(session_id, cwd, bridge, messages)
        return session_id

    async def prompt(
        self,
        session_id: str,
        text: str,
        emit_update: EmitUpdateFn,
        request_permission: RequestPermissionFn,
    ) -> Mapping[str, Any]:
        session = self._sessions.get(session_id)
        if session is None:
            raise ValueError(f"Unknown sessionId: {session_id}")
        tool_map = {tool.name: tool for tool in session.bridge.tools}
        cancel_event = session.cancel_event
        session.messages.append({"role": "user", "content": text})

        async def _check_permission(tool_name: str, arguments: Mapping[str, Any]) -> bool:
            tool_def = tool_map.get(tool_name)
            side_effect = (
                tool_def.side_effect
                if tool_def is not None and tool_def.side_effect != "read_only"
                else ("execute_run" if tool_name in _EXECUTE_RUN_FALLBACK_TOOLS else "write_config")
            )
            response = await request_permission(
                {
                    "toolCall": {"title": tool_name, "rawInput": dict(arguments)},
                    "sideEffect": side_effect,
                    "options": [
                        {"optionId": "allow_once", "name": "Allow once", "kind": "allow_once"},
                        {"optionId": "reject", "name": "Reject", "kind": "reject_once"},
                    ],
                }
            )
            outcome = response.get("outcome") if isinstance(response, Mapping) else None
            return (
                isinstance(outcome, Mapping)
                and outcome.get("outcome") == "selected"
                and outcome.get("optionId") == "allow_once"
            )

        try:
            result = await self._core.run_turn(
                session.messages,
                tools=session.bridge.tools,
                execute_tool=session.bridge.call_tool,
                on_event=emit_update,
                request_permission=_check_permission if self._ask_permission_for_writes else None,
                cancelled=cancel_event,
            )
        finally:
            # Replace with a fresh Event after completion so early session/cancel
            # arriving before prompt() started is never cleared and swallowed.
            session.cancel_event = asyncio.Event()
        session.messages = result.messages
        payload: dict[str, Any] = {"stopReason": result.stop_reason, "outputText": result.output_text}
        if result.reported_usage is not None:
            payload["usage"] = result.reported_usage
        return payload

    async def cancel(self, session_id: str) -> None:
        session = self._sessions.get(session_id)
        if session is not None:
            session.cancel_event.set()

    async def close_session(self, session_id: str) -> None:
        session = self._sessions.pop(session_id, None)
        if session is not None:
            session.cancel_event.set()
            await session.bridge.close()

    async def close(self) -> None:
        for session in list(self._sessions.values()):
            await session.bridge.close()
        self._sessions.clear()
        await self._core.aclose()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="corsi-liteagent-acp", description="Run LiteAgent as an ACP stdio server.")
    parser.add_argument("--model", help="Model name override (default: MODEL_NAME env var).")
    parser.add_argument("--base-url", help="OpenAI-compatible base URL override.")
    parser.add_argument("--api-key", help="API key override.")
    parser.add_argument("--system-prompt", help="System prompt override.")
    parser.add_argument("--allow-history-load", action="store_true", help="Accept Lab-projected chat history.")
    parser.add_argument("--stream", action="store_true", help="Forward model text deltas over ACP.")
    parser.add_argument("--max-turns", type=int, default=10, help="Maximum ReAct iterations per prompt.")
    parser.add_argument(
        "--ask-permission-for-writes",
        action="store_true",
        help="Send ACP session/request_permission before non-read-only MCP tools.",
    )
    return parser.parse_args(argv)


async def _serve(args: argparse.Namespace) -> None:
    system_prompt = args.system_prompt or _load_candidate_system_prompt(os.environ.get("CORSI_CANDIDATE_DIR"))
    config = LiteAgentCoreConfig.from_env(
        model=args.model,
        api_key=args.api_key,
        base_url=args.base_url,
        system_prompt=system_prompt,
        max_turns=args.max_turns,
        stream=args.stream,
    )
    backend = LiteAgentAcpBackend(
        LiteAgentCore(config),
        ask_permission_for_writes=args.ask_permission_for_writes,
    )
    server = ACPServer(
        backend,
        agent_info={"name": "corsi-liteagent", "version": "0.1.0"},
        agent_capabilities={
            "loadSession": args.allow_history_load,
            "corsiHistory": args.allow_history_load,
            "closeSession": True,
        },
    )
    try:
        await server.serve()
    finally:
        await backend.close()


def main(argv: list[str] | None = None) -> int:
    """Start the LiteAgent ACP stdio server."""
    args = _parse_args(argv)
    asyncio.run(_serve(args))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
