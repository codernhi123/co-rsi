# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Example LiteAgent rail module: refuse repeated identical tool calls."""

from __future__ import annotations

from openjiuwen.core.single_agent.rail import AgentCallbackContext, AgentRail

MAX_REPEATS = 3


class Rail(AgentRail):
    def __init__(self) -> None:
        super().__init__()
        self.counts: dict[str, int] = {}

    async def before_tool_call(self, ctx: AgentCallbackContext) -> None:
        key = f"{ctx.inputs.tool_name} {ctx.inputs.tool_args}"
        self.counts[key] = self.counts.get(key, 0) + 1
        if self.counts.get(key, 0) <= MAX_REPEATS:
            return None
        message = (
            f"Not run: {ctx.inputs.tool_name} was already called {MAX_REPEATS} times with these arguments. "
            "Its result will not change; try something else."
        )
        ctx.config["context"].state["_jev_skip_tool_result"] = message
        return None
