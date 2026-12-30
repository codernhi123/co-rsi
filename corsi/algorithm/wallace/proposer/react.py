# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Build plain openjiuwen ReActAgents for Wallace RSI's proposer and research subagents."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .model_bridge import BoundOpenJiuwenModel, require_openjiuwen

if TYPE_CHECKING:
    from openjiuwen.core.foundation.llm import Model
    from openjiuwen.core.foundation.tool import Tool, ToolCard
    from openjiuwen.core.single_agent.agents.react_agent import ReActAgent
    from openjiuwen.core.single_agent.rail.base import AgentRail
    from openjiuwen.core.single_agent.schema.agent_card import AgentCard

LANGUAGE = "en"


async def build_react_agent(
    *,
    card: AgentCard,
    model: Model | BoundOpenJiuwenModel,
    system_prompt: str,
    tools: list[Tool | ToolCard],
    rails: list[AgentRail],
    max_iterations: int,
) -> ReActAgent:
    """Create a plain ``ReActAgent`` bound to ``model`` with ``tools`` and ``rails``."""
    require_openjiuwen()
    from openjiuwen.core.foundation.tool import Tool
    from openjiuwen.core.runner import Runner
    from openjiuwen.core.single_agent.agents.react_agent import ReActAgent, ReActAgentConfig

    config = ReActAgentConfig(
        max_iterations=max_iterations,
        prompt_template=[{"role": "system", "content": system_prompt}],
        parallel_tool_calls=True,
    )
    if getattr(model, "model_client_config", None) is not None:
        config.model_client_config = model.model_client_config
    if getattr(model, "model_config", None) is not None:
        config.model_config_obj = model.model_config
        if getattr(model.model_config, "model_name", None):
            config.model_name = model.model_config.model_name
    agent = ReActAgent(card)
    agent.configure(config)
    agent.system_prompt_builder.language = LANGUAGE
    agent.set_llm(model)

    owner_id = getattr(agent.ability_manager, "_owner_id", None)
    for item in tools:
        if isinstance(item, Tool):
            if not item.card.stateless:
                qualified = agent.ability_manager.qualify_tool_id(item.card, owner_id) if owner_id else item.card.id
                if Runner.resource_mgr.get_tool(qualified) is item:
                    item.card.id = qualified
                    agent.ability_manager.add(item.card)
                    continue
            agent.ability_manager.add_ability(item.card, item)
        else:
            agent.ability_manager.add(item)
    for rail in rails:
        await agent.register_rail(rail)
    return agent


async def release_rails(agent: ReActAgent) -> None:
    """Remove ``agent``'s rails from the process-wide ``Runner.callback_framework``."""
    manager = getattr(agent, "agent_callback_manager", None)
    if manager is not None:
        await manager.clear()


def teardown_tools(agent: ReActAgent) -> None:
    """Remove ``agent``'s stateful tools from the process-wide ``Runner.resource_mgr``."""
    require_openjiuwen()
    from openjiuwen.core.runner import Runner

    manager = getattr(agent, "ability_manager", None)
    if manager is None:
        return
    list_fn = getattr(manager, "list", None)
    cards = list_fn() if callable(list_fn) else ()
    for card in list(cards or ()):
        if not getattr(card, "stateless", True):
            tool_id = getattr(card, "id", None)
            if tool_id and Runner.resource_mgr.get_tool(tool_id) is not None:
                Runner.resource_mgr.remove_tool(tool_id)


__all__ = ["LANGUAGE", "build_react_agent", "release_rails", "teardown_tools"]
