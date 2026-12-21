# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Fixed candidate tool. The model supplies text commands only."""

import asyncio
import json

TOOLS = [
    {
        "name": "alfworld_step",
        "description": "Apply one text action to the current household and observe the result. Stop when done.",
        "parameters": {
            "type": "object",
            "properties": {"action": {"type": "string", "maxLength": 512}},
            "required": ["action"],
            "additionalProperties": False,
        },
    }
]


async def exchange(port, token, action=None):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(json.dumps(dict(token=token, action=action)).encode() + b"\n")
        await writer.drain()
        if action is not None:
            return json.loads(await reader.readline())
    finally:
        writer.close()
        await writer.wait_closed()


async def alfworld_step(args, invocation):
    if not isinstance(args, dict) or set(args) != {"action"}:
        raise ValueError("Supply an action only")
    action = args["action"]
    if not isinstance(action, str) or not action.strip() or len(action) > 512:
        raise ValueError("Supply one nonempty action of at most 512 characters")
    if action.splitlines() != [action]:
        raise ValueError("Use a single command")
    root = invocation.context.working_dir
    config = json.loads((root / ".alfworld.json").read_bytes())
    try:
        observation = await asyncio.wait_for(exchange(**config, action=action.strip()), timeout=15)
    except Exception:
        (root / ".alfworld-error").touch()
        raise RuntimeError("ALFWorld simulator unavailable") from None
    return json.dumps(observation, ensure_ascii=False)
