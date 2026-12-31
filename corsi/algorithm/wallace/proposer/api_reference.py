# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""LiteAgent API source lookup tool and tool/rail examples for Wallace RSI's proposer."""

from __future__ import annotations

import asyncio
import importlib
import inspect
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from corsi.algorithm.wallace.surfaces import CODE_SURFACES

if TYPE_CHECKING:
    from openjiuwen.core.foundation.tool import LocalFunction

LOOKUP_TOOL = "lookup_api"
EXAMPLES = Path(__file__).parent / "examples"

_LITEAGENT = "corsi.harness.liteagent.resources.runtime.agent"
_LITEAGENT_RAIL = "corsi.harness.liteagent.resources.runtime.rail_base"
_FOLDERS = {"tool": "tools", "rail": "rails"}

LITEAGENT_API: dict[str, str] = {
    "AgentRail": _LITEAGENT_RAIL,
    "AgentCallbackContext": _LITEAGENT_RAIL,
    "AgentCallbackEvent": _LITEAGENT_RAIL,
    "ModelCallInputs": _LITEAGENT_RAIL,
    "ToolCallInputs": _LITEAGENT_RAIL,
    "AssistantResponse": _LITEAGENT_RAIL,
    "BaseMessage": _LITEAGENT_RAIL,
    "ToolCall": _LITEAGENT_RAIL,
    "ToolInfo": _LITEAGENT_RAIL,
    "ToolMessage": _LITEAGENT_RAIL,
    "ToolInvocation": _LITEAGENT,
    "Context": _LITEAGENT,
    "LiteAgent": _LITEAGENT,
}

API: dict[str, str] = LITEAGENT_API


def api_table(layout: str = "liteagent") -> dict[str, str]:
    """Return the listed LiteAgent API classes."""
    _ = layout
    return LITEAGENT_API


def render_examples(surfaces: Sequence[str], *, layout: str = "liteagent") -> str:
    """Render example LiteAgent tool and rail files."""
    _ = layout
    subdir = EXAMPLES / "liteagent"
    blocks: list[str] = []
    for surface in CODE_SURFACES:
        if surface not in surfaces:
            continue
        folder_name = _FOLDERS.get(surface, f"{surface}s")
        folder = subdir / folder_name
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.py.txt")):
            lines = path.read_text(encoding="utf-8").splitlines()
            if lines and lines[0].startswith("# Copyright"):
                lines = lines[1:]
            body = "\n".join(lines).strip()
            name = path.name.removesuffix(".txt")
            blocks.append(f"{folder_name}/{name}\n```python\n{body}\n```")
    return "\n\n".join(blocks)


def lookup(name: str, *, layout: str = "liteagent") -> str:
    """Return the Python source of one listed LiteAgent class."""
    table = api_table(layout)
    cleaned = name.strip()
    module = table.get(cleaned)
    if module is None:
        return f"{name!r} is not listed. Listed: {', '.join(table)}."
    return inspect.getsource(getattr(importlib.import_module(module), cleaned))


def lookup_tool(*, layout: str = "liteagent") -> LocalFunction:
    """Build the ``lookup_api`` LocalFunction tool for Wallace RSI's ReAct proposer."""
    from .model_bridge import require_openjiuwen

    require_openjiuwen()
    from openjiuwen.core.foundation.tool import tool

    table = api_table(layout)
    runtime_label = "LiteAgent"

    @tool(
        name=LOOKUP_TOOL,
        description=(
            f"Give the source of a {runtime_label} class that tools and rails use, with its docstrings and type hints. "
            f"Read it for a detail the example tool and rail do not show. Classes: {', '.join(table)}."
        ),
        input_params={
            "type": "object",
            "properties": {"name": {"type": "string", "description": "The class's name, such as ToolCallInputs."}},
            "required": ["name"],
        },
    )
    async def lookup_api(name: str) -> str:
        return await asyncio.to_thread(lookup, name, layout=layout)

    return lookup_api
