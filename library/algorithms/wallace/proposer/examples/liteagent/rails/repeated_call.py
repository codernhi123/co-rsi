# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Example rail: refuse a tool call the agent has already made, with the same arguments, too often."""

from openjiuwen.core.single_agent.rail import AgentCallbackContext, AgentRail

MAX_REPEATS = 3


class Rail(AgentRail):
    def __init__(self) -> None:
        # The class must be named Rail and built with no arguments, once per episode: its state lasts the episode.
        super().__init__()
        self.counts: dict[str, int] = {}

    async def before_tool_call(self, ctx: AgentCallbackContext) -> None:
        # ctx.inputs is a ToolCallInputs: tool_call, and its tool_name and tool_args as the model wrote them.
        key = f"{ctx.inputs.tool_name} {ctx.inputs.tool_args}"
        self.counts[key] = self.counts.get(key, 0) + 1
        if self.counts.get(key, 0) <= MAX_REPEATS:
            return None
        # Refuse the call on LiteAgent: the tool does not run, and the model gets this message as the call's result.
        message = (
            f"Not run: {ctx.inputs.tool_name} was already called {MAX_REPEATS} times with these arguments. "
            "Its result will not change; try something else."
        )
        ctx.config["context"].state["_jev_skip_tool_result"] = message
        return None
