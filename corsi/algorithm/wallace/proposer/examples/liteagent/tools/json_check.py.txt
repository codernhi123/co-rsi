# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Example tool: whether a text is valid JSON, and where it breaks."""

import json

# TOOLS must be a literal list of dicts (read statically); each name matches an async def below.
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
    # args holds the model's arguments as parameters describes them; return the string the model sees.
    try:
        json.loads(str(args.get("text", "")))
    except json.JSONDecodeError as exc:
        return f"invalid JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}"
    return "valid JSON"
