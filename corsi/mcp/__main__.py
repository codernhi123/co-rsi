# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Allow running the CO-RSI MCP server via `python -m corsi.mcp`."""

from corsi.mcp.server import main

if __name__ == "__main__":
    raise SystemExit(main())
