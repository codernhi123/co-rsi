# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Example LiteAgent tool module: check whether text is valid JSON."""

from __future__ import annotations

import json

TOOLS = [
    {
        "name": "check_json",
        "description": "Check whether a text is valid JSON. On an error, returns line, column, and message.",
        "parameters": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "The JSON text to check."},
            },
            "required": ["text"],
        },
    }
]


async def check_json(args: dict, _invocation) -> str:
    """Validate JSON syntax and report location on error."""
    try:
        json.loads(str(args.get("text", "")))
    except json.JSONDecodeError as exc:
        return f"invalid JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}"
    return "valid JSON"
