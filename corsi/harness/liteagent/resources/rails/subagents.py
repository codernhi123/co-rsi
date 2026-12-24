# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Register delegation to declared roles within the current Task."""

import asyncio
from dataclasses import replace
from uuid import uuid4

try:
    from runtime.rail_base import AgentCard, AgentRail
except ImportError:
    from corsi.harness.liteagent.resources.runtime.rail_base import AgentCard, AgentRail


class Rail(AgentRail):
    def __init__(self, root, config):
        try:
            from runtime.workspace import parse_role, resource_path
        except ImportError:
            from corsi.harness.liteagent.resources.runtime.workspace import parse_role, resource_path

        self.roles = {
            name: parse_role(resource_path(root, f"sub_agents/{name}.md").read_text(encoding="utf-8"), name)
            for name in config.get("sub_agents", [])
        }

    def init(self, agent):
        if not self.roles:
            return
        catalog = "\n".join(f"- {name}: {role.description}" for name, role in self.roles.items())
        bundle = agent.config["context"].workspace
        bundle.system_prompt += "\n\n## Available sub-agents\n" + catalog
        bundle.register_tool(
            {
                "name": "delegate",
                "description": "Ask a listed role to solve a self-contained task. Include the evidence it needs.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "enum": list(self.roles)},
                        "task": {"type": "string"},
                    },
                    "required": ["name", "task"],
                    "additionalProperties": False,
                },
            },
            self.delegate,
            delegable=False,
        )

    async def delegate(self, args, invocation):
        name, task = args.get("name"), args.get("task")
        if not isinstance(name, str) or name not in self.roles:
            raise ValueError("Choose a sub-agent from the current catalog")
        if not isinstance(task, str) or not task.strip():
            raise ValueError("A delegation requires a non-empty task")
        ctx = invocation.context
        available = ctx.budget.remaining - 1
        if available <= 0:
            ctx.trace.event(
                "delegation_rejected",
                **ctx.identity,
                tool_call_id=invocation.id,
                child_agent_id=name,
                reason="shared turn budget exhausted",
            )
            raise ValueError("Shared model turn budget exhausted for delegation")
        role = self.roles[name]
        tools = {key: tool for key, tool in invocation.tools.items() if tool.delegable and key in role.tools}
        child = replace(
            ctx,
            workspace=replace(ctx.workspace, system_prompt=role.prompt, tools=tools, rails=[]),
            question=task,
            max_turns=min(available, role.max_turns),
            agent_id=name,
            delegation_id=uuid4().hex,
            turn=0,
            state={},
        )
        lineage = dict(**child.identity, parent_agent_id=ctx.agent_id, parent_turn=ctx.turn, tool_call_id=invocation.id)
        ctx.trace.event("delegation_start", **lineage)
        reason = "interrupted"
        try:
            agent = type(invocation.agent)(AgentCard(id=child.delegation_id, name=name))
            result = await agent.configure({"context": child}).invoke(task)
            reason = result["stop_reason"]
            if reason != "completed":
                raise ValueError(reason)
            return result["answer"]
        except asyncio.CancelledError:
            reason = "cancelled"
            raise
        finally:
            ctx.trace.event("delegation_end", **lineage, stop_reason=reason, turns=child.turn)
