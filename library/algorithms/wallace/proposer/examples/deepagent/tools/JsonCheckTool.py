# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Example DeepAgent tool: whether a text is valid JSON, and where it breaks."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

from openjiuwen.core.foundation.tool import Tool, ToolCard, ToolOutput


class JsonCheckTool(Tool):
    def __init__(self) -> None:
        super().__init__(
            ToolCard(
                name="check_json",
                description="Check whether a text is valid JSON. On an error, gives its line, column and message.",
                input_params={
                    "type": "object",
                    "properties": {"text": {"type": "string", "description": "The JSON text to check."}},
                    "required": ["text"],
                },
            )
        )

    async def invoke(self, inputs: dict[str, Any], **kwargs: Any) -> ToolOutput:
        _ = kwargs
        try:
            json.loads(str(inputs.get("text", "")))
        except json.JSONDecodeError as exc:
            return ToolOutput(success=False, error=f"invalid JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}")
        return ToolOutput(success=True, data={"content": "valid JSON"})

    async def stream(self, inputs: dict[str, Any], **kwargs: Any) -> AsyncIterator[ToolOutput]:
        yield await self.invoke(inputs, **kwargs)
