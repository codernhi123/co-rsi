# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""OpenJiuwen API source lookup tool and dual-layout tool/rail examples for Wallace RSI's proposer."""

from __future__ import annotations

import asyncio
import importlib
import inspect
from collections.abc import Sequence
from pathlib import Path

from openjiuwen.core.foundation.tool import LocalFunction, tool

from library.algorithms.wallace.surfaces import CODE_SURFACES

LOOKUP_TOOL = "lookup_api"
EXAMPLES = Path(__file__).parent / "examples"

_TOOL = "openjiuwen.core.foundation.tool"
_RAIL = "openjiuwen.core.single_agent.rail"
_LLM = "openjiuwen.core.foundation.llm"
_FOLDERS = {"tool": "tools", "rail": "rails"}

API: dict[str, str] = {
    "Tool": _TOOL,
    "ToolCard": _TOOL,
    "ToolOutput": _TOOL,
    "AgentRail": _RAIL,
    "AgentCallbackContext": _RAIL,
    "AgentCallbackEvent": _RAIL,
    "InvokeInputs": _RAIL,
    "ModelCallInputs": _RAIL,
    "ToolCallInputs": _RAIL,
    "AssistantMessage": _LLM,
    "ToolCall": _LLM,
    "ToolMessage": _LLM,
}


def render_examples(surfaces: Sequence[str], *, layout: str = "deepagent") -> str:
    """Render example tool and rail files for ``layout`` ('deepagent' or 'liteagent')."""
    subdir = EXAMPLES / ("liteagent" if layout == "liteagent" else "deepagent")
    blocks: list[str] = []
    for surface in CODE_SURFACES:
        if surface not in surfaces:
            continue
        folder_name = _FOLDERS.get(surface, f"{surface}s")
        folder = subdir / folder_name
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.py")):
            body = path.read_text(encoding="utf-8").strip()
            blocks.append(f"{folder_name}/{path.name}\n```python\n{body}\n```")
    return "\n\n".join(blocks)


def lookup(name: str) -> str:
    """Return the Python source of one listed openjiuwen class."""
    cleaned = name.strip()
    module = API.get(cleaned)
    if module is None:
        return f"{name!r} is not listed. Listed: {', '.join(API)}."
    return inspect.getsource(getattr(importlib.import_module(module), cleaned))


def lookup_tool() -> LocalFunction:
    """Build the ``lookup_api`` LocalFunction tool for Wallace RSI's ReAct proposer."""

    @tool(
        name=LOOKUP_TOOL,
        description=(
            "Give the source of an openjiuwen class that tools and rails use, with its docstrings and type hints. "
            f"Read it for a detail the example tool and rail do not show. Classes: {', '.join(API)}."
        ),
        input_params={
            "type": "object",
            "properties": {"name": {"type": "string", "description": "The class's name, such as ToolCallInputs."}},
            "required": ["name"],
        },
    )
    async def lookup_api(name: str) -> str:
        return await asyncio.to_thread(lookup, name)

    return lookup_api
