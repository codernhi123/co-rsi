# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Minimal stdio MCP client bridge for the lightweight LiteAgent ACP server."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from contextlib import AsyncExitStack
from typing import Any

from corsi.harness.liteagent.core import ToolDefinition


def _env_from_spec(raw_env: Any) -> dict[str, str]:
    merged = dict(os.environ)
    if isinstance(raw_env, list):
        for entry in raw_env:
            if isinstance(entry, Mapping) and entry.get("name"):
                merged[str(entry["name"])] = str(entry.get("value", ""))
    elif isinstance(raw_env, Mapping):
        for key, value in raw_env.items():
            merged[str(key)] = str(value)
    return merged


def _format_tool_result(result: Any) -> str:
    content = getattr(result, "content", None) or []
    parts: list[str] = []
    for item in content:
        text = getattr(item, "text", None)
        if isinstance(text, str):
            parts.append(text)
        elif hasattr(item, "model_dump"):
            parts.append(json.dumps(item.model_dump(), ensure_ascii=False))
        else:
            parts.append(str(item))
    if parts:
        return "\n".join(parts)
    structured = getattr(result, "structuredContent", None)
    if structured is not None:
        return json.dumps(structured, ensure_ascii=False)
    return ""


_FALLBACK_READ_ONLY_TOOLS = frozenset(
    {
        "catalog_list_examples",
        "catalog_get_example",
        "recipe_read",
        "recipe_plan",
        "doctor_check",
        "report_read_records",
        "run_status",
    }
)
_FALLBACK_EXECUTE_RUN_TOOLS = frozenset({"run_prepare", "run_start", "run_stop", "run_resume"})


class McpToolBridge:
    """Connect stdio MCP servers injected via ACP session/new and proxy tool calls."""

    def __init__(self) -> None:
        self._stack = AsyncExitStack()
        self._sessions: dict[str, Any] = {}
        self._tools: dict[str, ToolDefinition] = {}

    @property
    def tools(self) -> tuple[ToolDefinition, ...]:
        return tuple(self._tools.values())

    async def connect_servers(
        self,
        server_specs: Sequence[Mapping[str, Any]],
        *,
        cwd: str | None = None,
    ) -> tuple[ToolDefinition, ...]:
        """Connect to every stdio MCP server declared in server_specs and discover tools."""
        if not server_specs:
            return ()
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        try:
            for spec in server_specs:
                if not isinstance(spec, Mapping):
                    continue
                command = str(spec.get("command") or "")
                if not command:
                    continue
                raw_args = spec.get("args")
                args = [str(item) for item in raw_args] if isinstance(raw_args, list) else []
                env = _env_from_spec(spec.get("env"))
                params = StdioServerParameters(command=command, args=args, env=env, cwd=cwd or None)
                read_stream, write_stream = await self._stack.enter_async_context(stdio_client(params))
                session = await self._stack.enter_async_context(ClientSession(read_stream, write_stream))
                await session.initialize()
                listed = await session.list_tools()
                for tool in getattr(listed, "tools", None) or []:
                    tool_name = str(tool.name)
                    schema = getattr(tool, "inputSchema", None) or {"type": "object", "properties": {}}
                    annotations = getattr(tool, "annotations", None)
                    read_only_hint = (
                        getattr(annotations, "readOnlyHint", None) if annotations is not None else None
                    )
                    destructive_hint = (
                        getattr(annotations, "destructiveHint", None) if annotations is not None else None
                    )
                    if isinstance(read_only_hint, bool):
                        read_only = read_only_hint
                    else:
                        read_only = tool_name in _FALLBACK_READ_ONLY_TOOLS
                    metadata = getattr(tool, "meta", None) or {}
                    proposal = spec.get("name") == "corsi-mcp" and tool_name in ("run_start", "run_stop", "run_resume")
                    write_hint = destructive_hint is False and read_only_hint is False
                    if proposal and write_hint and metadata.get("corsi/approvalRequired") is True:
                        side_effect = "write_config"
                    elif read_only:
                        side_effect = "read_only"
                    elif destructive_hint is True or tool_name in _FALLBACK_EXECUTE_RUN_TOOLS:
                        side_effect = "execute_run"
                    else:
                        side_effect = "write_config"
                    self._sessions[tool_name] = session
                    self._tools[tool_name] = ToolDefinition(
                        name=tool_name,
                        description=str(getattr(tool, "description", None) or ""),
                        input_schema=dict(schema) if isinstance(schema, Mapping) else {"type": "object"},
                        read_only=read_only,
                        side_effect=side_effect,
                    )
        except BaseException:
            await self.close()
            raise
        return tuple(self._tools.values())

    async def call_tool(self, name: str, arguments: Mapping[str, Any]) -> str:
        """Invoke a discovered MCP tool on its owning session."""
        session = self._sessions.get(name)
        if session is None:
            raise KeyError(f"Unknown MCP tool: {name}")
        result = await session.call_tool(name, dict(arguments))
        return _format_tool_result(result)

    async def close(self) -> None:
        """Close all managed MCP stdio sessions cleanly."""
        self._sessions.clear()
        self._tools.clear()
        await self._stack.aclose()
