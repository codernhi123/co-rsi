# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AI Agent MCP entry shell (sibling top-level package alongside cli/ and lab/)."""

from corsi.mcp.server import build_mcp_server, main
from corsi.mcp.tools import CorsiMcpService, ToolSpec

__all__ = [
    "CorsiMcpService",
    "ToolSpec",
    "build_mcp_server",
    "main",
]
