# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Execute model/tool turns from the selected LiteAgent candidate."""

import asyncio
import json
import re
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from . import workspace
from .rail_base import (
    AgentCallbackContext,
    AgentCard,
    AssistantResponse,
    BaseAgent,
    BaseMessage,
    BaseStreamMode,
    ModelCallInputs,
    OutputSchema,
    ToolCall,
    ToolCallInputs,
    ToolInfo,
    ToolMessage,
)
from .rail_base import (
    AgentCallbackEvent as Event,
)
from .trace import Trace


@dataclass
class TurnBudget:
    remaining: int


@dataclass
class Context:
    workspace: workspace.WorkspaceBundle
    trace: Trace
    working_dir: Path
    question: str
    web: dict
    model_call: object
    max_turns: int
    budget: TurnBudget
    agent_id: str = "liteagent"
    delegation_id: str | None = None
    turn: int = 0
    state: dict = field(default_factory=dict)
    tool_history: list = field(default_factory=list)
    role_calls: dict = field(default_factory=dict)
    persistent_shell: object | None = None

    @property
    def identity(self):
        return {"agent_id": self.agent_id, "delegation_id": self.delegation_id}


@dataclass(frozen=True)
class ToolInvocation:
    agent: BaseAgent
    context: Context
    id: str
    tools: Mapping[str, workspace.Tool]


def _rail_result(result):
    """Map the SDK's terminal payload to LiteAgent's text result."""
    output = result.get("output")
    completed = (
        result.get("result_type") in (None, "answer") and not result.get("error") and not result.get("cancelled")
    )
    if completed and isinstance(output, str) and output.strip():
        return output, "completed"
    detail = result.get("error") or result.get("reason") or output or "No answer supplied"
    return "", f"rail_force_finish: {detail}"


class LiteAgent(BaseAgent):
    """One request-local kernel used by both parent and delegated agents."""

    def __init__(self, card):
        super().__init__(card)

    def configure(self, config):
        self._config = dict(config)
        return self

    def register_tool(self, schema, call, *, delegable=True):
        ctx = self.config["context"]
        if ctx.turn:
            raise ValueError("Register tools before model turns begin")
        ctx.workspace.register_tool(schema, call, delegable=delegable, extension=True)

    async def invoke(self, inputs, session=None):
        ctx = self.config["context"]
        question = inputs["user_input"] if isinstance(inputs, dict) else inputs
        callbacks = AgentCallbackContext(agent=self, config=self.config, session=session)
        registered = []
        try:
            for rail in sorted(ctx.workspace.rails, key=lambda item: -item.priority):
                await self.register_rail(rail)
                registered.append(rail)
            messages = [
                {"role": "system", "content": ctx.workspace.system_prompt},
                *deepcopy(self.config.get("history", [])),
                {"role": "user", "content": question},
            ]
            if self.config.get("text_only") and ctx.workspace.tools:
                raise ValueError("Invalid text-only conversation history")
            answer, reason = await self._turns(ctx, messages, callbacks)
        finally:
            for rail in reversed(registered):
                await self.unregister_rail(rail)
        return {"answer": answer, "stop_reason": reason, "turns": ctx.turn, "messages": messages}

    async def stream(self, inputs, session=None, stream_modes=None):
        result = await self.invoke(inputs, session)
        if stream_modes is None or BaseStreamMode.OUTPUT in stream_modes:
            yield OutputSchema(type="answer", index=0, payload=result)

    async def _tool(self, ctx, call, callbacks, allowed):
        original_id = call.id
        name = requested = call.name
        arguments = call.arguments
        metadata = {}
        event = ToolCallInputs(
            tool_call=call.model_copy(deep=True), tool_name=name, tool_args=arguments, react_iteration=ctx.turn
        )
        callbacks.inputs = event
        try:
            if name not in allowed:
                raise ValueError(f"Unavailable tool: {name}")
            await callbacks.fire(Event.BEFORE_TOOL_CALL)
            finish = callbacks.consume_force_finish()
            if finish is not None:
                return None, finish
            name = event.tool_name
            if name not in allowed:
                raise ValueError(f"Unavailable tool: {name}")
            arguments = event.tool_args
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except ValueError:
                    arguments = None
            if not isinstance(arguments, dict):
                raise ValueError("Tool arguments must be a JSON object")
            executed_args = deepcopy(arguments)
            if "_jev_skip_tool_result" in ctx.state:
                value = ctx.state.pop("_jev_skip_tool_result")
            else:
                invocation = ToolInvocation(self, ctx, original_id, allowed)
                value = await allowed[name].call(arguments, invocation)
            content = str(getattr(value, "content", value) if value is not None else "")
            metadata = dict(getattr(value, "metadata", {}) or {})
        except Exception as exc:
            from corsi.contracts.environment import EnvironmentChannelError

            if isinstance(exc, EnvironmentChannelError):
                raise
            executed_args = deepcopy(arguments)
            value = content = f"Tool {name} error: {exc}"
        event.tool_name, event.tool_args = name, arguments
        event.tool_result = value
        event.tool_msg = ToolMessage(tool_call_id=original_id, content=content)
        await callbacks.fire(Event.AFTER_TOOL_CALL)
        finish = callbacks.consume_force_finish()
        output = event.tool_msg.content
        ctx.tool_history.append(dict(tool=name, args=executed_args, result=output))
        ctx.trace.event(
            "tool_call",
            **ctx.identity,
            turn=ctx.turn,
            tool=requested,
            executed_name=name,
            tool_call_id=original_id,
            args=executed_args,
            result=content,
            model_result=output,
            result_metadata=metadata,
        )
        return output, finish

    async def _turns(self, ctx, messages, callbacks):
        final_only = False

        while ctx.turn < ctx.max_turns and ctx.budget.remaining:
            ctx.turn += 1
            ctx.budget.remaining -= 1
            offered = (
                ctx.workspace.tools.copy()
                if ctx.turn < ctx.max_turns and ctx.budget.remaining and not final_only
                else {}
            )
            inputs = ModelCallInputs(
                messages=deepcopy(messages),
                tools=[ToolInfo(**deepcopy(tool.schema)) for tool in offered.values()] or None,
                react_iteration=ctx.turn,
            )
            callbacks.inputs = inputs
            try:
                await callbacks.fire(Event.BEFORE_MODEL_CALL)
                finish = callbacks.consume_force_finish()
                if finish is not None:
                    return _rail_result(finish.result)
                messages[:] = [
                    message.model_dump(exclude_none=True)
                    if isinstance(message, BaseMessage) or hasattr(message, "model_dump")
                    else message
                    for message in inputs.messages
                ]
                inputs.messages = messages
                names = dict.fromkeys(item.name for item in inputs.tools or [])
                selected = {name: offered[name] for name in names if name in offered}
                allowed = MappingProxyType(selected)
                allowed_tools = allowed.values()
                schemas = [{"type": "function", "function": tool.schema} for tool in allowed_tools]
                inputs.tools = [ToolInfo(**tool.schema) for tool in allowed.values()] or None
                ctx.trace.event("model_turn", **ctx.identity, turn=ctx.turn)
                model = ctx.role_calls.get(ctx.agent_id, ctx.model_call)
                inputs.response = await model(
                    messages,
                    tools=schemas or None,
                )
                await callbacks.fire(Event.AFTER_MODEL_CALL)
                finish = callbacks.consume_force_finish()
                if finish is not None:
                    return _rail_result(finish.result)
                assistant = inputs.response
                calls = assistant.tool_calls or []
                content = assistant.content or ""
                if calls and not schemas:
                    raise ValueError("Model requested a tool on the final text-only turn")
                ids = [call.id for call in calls]
                invalid_ids = any(not isinstance(key, str) or not key for key in ids)
                if invalid_ids or len(set(ids)) != len(ids):
                    raise ValueError("Model returned missing or duplicate tool call IDs")
            except Exception as exc:
                return "", f"llm_error: {exc}"
            ctx.trace.event("assistant", **ctx.identity, turn=ctx.turn, content=content)
            if not calls:
                feedback = ctx.state.pop("_jev_continue_feedback", None)
                if feedback and ctx.turn < ctx.max_turns and ctx.budget.remaining:
                    messages.extend(
                        [
                            {"role": "assistant", "content": content},
                            {"role": "user", "content": feedback},
                        ]
                    )
                    continue
                answer = content.strip()
                if answer and not re.search(r"<｜｜DSML｜｜\s*(?:tool_calls|calls)>", answer):
                    messages.append({"role": "assistant", "content": answer})
                    return answer, "completed"
                if ctx.turn < ctx.max_turns and ctx.budget.remaining and not final_only:
                    messages.append({"role": "user", "content": "Return the final answer as text."})
                    final_only = True
                    continue
                if ctx.turn < ctx.max_turns and ctx.budget.remaining:
                    return "", "llm_error: model returned no final answer text"
                break
            message = {
                "role": "assistant",
                "content": content,
                "tool_calls": [
                    dict(
                        id=call.id,
                        type="function",
                        function={
                            "name": call.name,
                            "arguments": call.arguments,
                        },
                    )
                    for call in calls
                ],
            }
            if assistant.reasoning_content:
                message["reasoning_content"] = assistant.reasoning_content
            messages.append(message)
            for call in calls:
                try:
                    output, finish = await self._tool(ctx, call, callbacks, allowed)
                except Exception as exc:
                    from corsi.contracts.environment import EnvironmentChannelError

                    if isinstance(exc, EnvironmentChannelError):
                        return "", f"EnvironmentInfrastructureError: {exc}"
                    raise
                if output is not None:
                    messages.append({"role": "tool", "tool_call_id": call.id, "content": output})
                if finish is not None:
                    return _rail_result(finish.result)
        return "", "max_turns_reached"


def _normalize_openai_base_url(raw_url: str) -> str:
    cleaned = raw_url.rstrip("/")
    suffix = "/chat/completions"
    if cleaned.endswith(suffix):
        return cleaned[: -len(suffix)]
    return cleaned


def _parse_chat_completion(response) -> AssistantResponse:
    choices = getattr(response, "choices", None) or []
    if not choices:
        raise ValueError("Model response returned no choices")
    choice = choices[0]
    finish_reason = getattr(choice, "finish_reason", None)
    msg = choice.message
    content = getattr(msg, "content", None) or ""
    raw_calls = getattr(msg, "tool_calls", None) or []
    if not isinstance(finish_reason, str) or not finish_reason:
        raise ValueError("Model response is missing finish_reason")
    if finish_reason == "stop" and raw_calls:
        raise ValueError("Model finish_reason 'stop' contradicts returned tool_calls")
    parsed_calls = [
        ToolCall(
            id=str(getattr(tc, "id", "") or ""),
            name=str(getattr(tc.function, "name", "") or ""),
            arguments=str(getattr(tc.function, "arguments", "") or "{}"),
        )
        for tc in raw_calls
    ]
    reasoning = getattr(msg, "reasoning_content", None)
    if reasoning is None:
        extra = getattr(msg, "model_extra", None)
        if isinstance(extra, Mapping):
            reasoning = extra.get("reasoning_content")
    return AssistantResponse(content=content, tool_calls=parsed_calls, reasoning_content=reasoning)


def model_call(config):
    from openai import AsyncOpenAI

    base_url = _normalize_openai_base_url(str(config["base_url"]))
    api_key = str(config["api_key"])
    model_name = str(config["model_name"])
    max_retries = max(1, int(config.get("llm_max_retries", 1)))

    async def invoke(messages, *, tools=None):
        client = AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            max_retries=0,
        )
        try:
            kwargs = {"model": model_name, "messages": messages}
            if tools:
                kwargs["tools"] = tools
            for attempt in range(max_retries):
                try:
                    response = await client.chat.completions.create(**kwargs)
                except Exception:
                    if attempt + 1 == max_retries:
                        raise
                    await asyncio.sleep(min(2**attempt, 5))
                else:
                    return _parse_chat_completion(response)
        finally:
            await client.close()

    return invoke


async def run(
    question,
    *,
    workspace_dir,
    emit,
    max_turns=100,
    working_dir,
    llm_config,
    web_config,
    system_prompt_append="",
    enable_file_tools=False,
    editable_paths=None,
    conversation_history=None,
    session_id=None,
    worker_history_deadline=None,
    persistent_shell=False,
    runtime_tools=None,
):
    resources = workspace.load(workspace_dir)
    if enable_file_tools:
        from corsi.harness.liteagent.resources.tools.files import attach

        attach(resources, Path(working_dir), editable_paths=editable_paths)
    if runtime_tools is not None:
        from corsi.harness.liteagent.runtime.env_tools import attach_liteagent_tools

        attach_liteagent_tools(resources, runtime_tools)
    if worker_history_deadline is not None:
        from corsi.harness.liteagent.runtime.history_tool import attach_history

        attach_history(resources, worker_history_deadline)
    history = conversation_history or []
    if conversation_history is not None and any(
        not isinstance(row, dict)
        or row.get("role") not in {"user", "assistant"}
        or not isinstance(row.get("content"), str)
        for row in history
    ):
        raise ValueError("Invalid text-only conversation history")
    resources.system_prompt += "\n\n" + system_prompt_append
    trace = Trace(emit)
    trace.event("run_start", question=question)
    ctx = Context(
        resources,
        trace,
        Path(working_dir),
        question,
        web_config,
        model_call(llm_config),
        max_turns,
        TurnBudget(max_turns),
    )
    ctx.role_calls = {
        role: model_call(dict(llm_config, base_url=address))
        for role, address in llm_config.get("role_addresses", {}).items()
    }
    if session_id:
        trace.event("session", session_id=session_id)
    if persistent_shell:
        from corsi.harness.liteagent.resources.tools.shell import PersistentShell

        ctx.persistent_shell = PersistentShell(Path(working_dir))
    instance = LiteAgent(AgentCard(id="liteagent", name="liteagent"))
    instance.configure({"context": ctx, "history": history, "text_only": conversation_history is not None})
    try:
        result = await instance.invoke({"user_input": question, "session_id": session_id})
    finally:
        if ctx.persistent_shell is not None:
            await ctx.persistent_shell.aclose()
    trace.event("run_end", stop_reason=result["stop_reason"], turns=ctx.turn)
    return result
