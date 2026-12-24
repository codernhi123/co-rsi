# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Zero-dependency runtime primitives replacing openjiuwen agent/rail imports inside LiteAgent."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class AgentCallbackEvent(Enum):
    """Lifecycle hooks dispatched by the standalone LiteAgent runtime."""

    BEFORE_MODEL_CALL = "before_model_call"
    AFTER_MODEL_CALL = "after_model_call"
    BEFORE_TOOL_CALL = "before_tool_call"
    AFTER_TOOL_CALL = "after_tool_call"


class BaseStreamMode(Enum):
    OUTPUT = "output"


@dataclass(frozen=True)
class OutputSchema:
    type: str
    index: int
    payload: Any


@dataclass(frozen=True)
class AgentCard:
    id: str
    name: str


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str

    def model_copy(self, *, deep: bool = False) -> ToolCall:
        if deep:
            return deepcopy(self)
        return ToolCall(id=self.id, name=self.name, arguments=self.arguments)


@dataclass
class ToolInfo:
    name: str
    description: str = ""
    parameters: dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})

    def __init__(
        self,
        name: str,
        description: str = "",
        parameters: dict[str, Any] | None = None,
        **_extra: Any,
    ) -> None:
        self.name = name
        self.description = description
        self.parameters = dict(parameters) if isinstance(parameters, dict) else {"type": "object", "properties": {}}


@dataclass
class BaseMessage:
    role: str
    content: str = ""

    def model_dump(self, *, exclude_none: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {"role": self.role, "content": self.content}
        if exclude_none:
            return {k: v for k, v in payload.items() if v is not None}
        return payload


@dataclass
class ToolMessage(BaseMessage):
    role: str = "tool"
    tool_call_id: str = ""
    content: str = ""

    def model_dump(self, *, exclude_none: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "role": self.role,
            "tool_call_id": self.tool_call_id,
            "content": self.content,
        }
        if exclude_none:
            return {k: v for k, v in payload.items() if v is not None}
        return payload


@dataclass
class AssistantResponse:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    reasoning_content: str | None = None


@dataclass
class ModelCallInputs:
    messages: list[Any]
    tools: list[ToolInfo] | None = None
    react_iteration: int = 0
    response: Any = None


@dataclass
class ToolCallInputs:
    tool_call: ToolCall
    tool_name: str
    tool_args: Any
    react_iteration: int = 0
    tool_result: Any = None
    tool_msg: ToolMessage | None = None


@dataclass
class ForceFinish:
    result: dict[str, Any]


class AgentRail:
    """Base class for LiteAgent lifecycle rails with zero external SDK dependency."""

    priority: int = 0

    @staticmethod
    def init(agent: Any) -> None:
        del agent

    @staticmethod
    def uninit(agent: Any) -> None:
        del agent

    @staticmethod
    async def before_model_call(ctx: AgentCallbackContext) -> None:
        del ctx

    @staticmethod
    async def after_model_call(ctx: AgentCallbackContext) -> None:
        del ctx

    @staticmethod
    async def before_tool_call(ctx: AgentCallbackContext) -> None:
        del ctx

    @staticmethod
    async def after_tool_call(ctx: AgentCallbackContext) -> None:
        del ctx


class AgentCallbackContext:
    """Mutable callback envelope passed to LiteAgent rails."""

    def __init__(self, *, agent: BaseAgent, config: dict[str, Any], session: Any = None) -> None:
        self.agent = agent
        self.config = config
        self.session = session
        self.inputs: Any = None
        self._force_finish: ForceFinish | None = None

    def request_force_finish(self, result: dict[str, Any]) -> None:
        self._force_finish = ForceFinish(result=dict(result))

    def consume_force_finish(self) -> ForceFinish | None:
        pending = self._force_finish
        self._force_finish = None
        return pending

    async def fire(self, event: AgentCallbackEvent) -> None:
        method_name = event.value
        for rail in self.agent.rails:
            handler = getattr(rail, method_name, None)
            if handler is not None:
                await handler(self)
            if self._force_finish is not None:
                return


class BaseAgent:
    """Minimal standalone agent container owning config and registered rails."""

    def __init__(self, card: AgentCard) -> None:
        self.card = card
        self._config: dict[str, Any] = {}
        self._rails: list[Any] = []

    @property
    def config(self) -> dict[str, Any]:
        return self._config

    @property
    def rails(self) -> tuple[Any, ...]:
        return tuple(self._rails)

    def configure(self, config: dict[str, Any]) -> BaseAgent:
        self._config = dict(config)
        return self

    async def register_rail(self, rail: Any) -> None:
        self._rails.append(rail)
        init = getattr(rail, "init", None)
        if callable(init):
            init(self)

    async def unregister_rail(self, rail: Any) -> None:
        if rail in self._rails:
            self._rails.remove(rail)
        uninit = getattr(rail, "uninit", None)
        if callable(uninit):
            uninit(self)
