# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Zero-openjiuwen lightweight ReAct core for LiteAgent using OpenAI-compatible HTTP."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

EmitEventFn = Callable[[Mapping[str, Any]], Awaitable[None]]
ToolExecutorFn = Callable[[str, Mapping[str, Any]], Awaitable[str]]
PermissionCallbackFn = Callable[[str, Mapping[str, Any]], Awaitable[bool]]


@dataclass(frozen=True)
class ToolDefinition:
    """Minimal OpenAI function tool schema shared between MCP and LiteAgentCore."""

    name: str
    description: str
    input_schema: Mapping[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})
    read_only: bool = True
    side_effect: str = "read_only"

    def to_openai_tool(self) -> dict[str, Any]:
        """Serialize into an OpenAI Chat Completions tool specification."""
        parameters = dict(self.input_schema) if isinstance(self.input_schema, Mapping) else {"type": "object"}
        parameters.setdefault("type", "object")
        parameters.setdefault("properties", {})
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": parameters,
            },
        }


@dataclass(frozen=True)
class LiteAgentCoreConfig:
    """Model connection and turn loop settings for the lightweight LiteAgent core."""

    model: str
    api_key: str = ""
    base_url: str | None = None
    system_prompt: str = "You are LiteAgent, a concise and helpful CO-RSI assistant."
    max_turns: int = 10
    max_history_messages: int = 40
    temperature: float | None = None
    timeout_sec: float = 120.0
    stream: bool = False

    @classmethod
    def from_env(
        cls,
        *,
        model: str | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
        system_prompt: str | None = None,
        max_turns: int = 10,
        stream: bool = False,
    ) -> LiteAgentCoreConfig:
        """Build configuration from explicit overrides or standard OpenAI-compatible env vars."""
        resolved_model = model or os.environ.get("MODEL_NAME") or os.environ.get("OPENAI_MODEL") or "gpt-4o-mini"
        resolved_key = api_key if api_key is not None else os.environ.get("OPENAI_API_KEY", "")
        resolved_url = base_url if base_url is not None else (os.environ.get("OPENAI_BASE_URL") or None)
        return cls(
            model=resolved_model,
            api_key=resolved_key,
            base_url=resolved_url,
            system_prompt=system_prompt or cls.system_prompt,
            max_turns=max_turns,
            stream=stream,
        )


@dataclass(frozen=True)
class CoreTurnResult:
    """Normalized output of one LiteAgentCore ReAct turn."""

    output_text: str
    stop_reason: str
    reported_usage: dict[str, int] | None
    messages: list[dict[str, Any]]


def _approval_receipt(name: str, content: str) -> str:
    if name not in ("propose_control", "run_start", "run_stop", "run_resume"):
        return ""
    try:
        receipt = json.loads(content)
    except (ValueError, TypeError):
        return ""
    if not isinstance(receipt, dict) or receipt.get("executed") is not False:
        return ""
    action = {"start": "启动", "stop": "停止", "resume": "恢复"}.get(receipt.get("pending_confirmation"))
    if name != "propose_control" and action:
        return f"已提出{action}实验的建议，请在独立版 Lab 对话历史中核对 MCP 确认卡。尚未执行。"
    return f"已提出{action}实验的建议，请在确认卡上核对。尚未执行。" if action else ""


def _truncate_history(messages: Sequence[dict[str, Any]], max_messages: int) -> list[dict[str, Any]]:
    if max_messages <= 0 or len(messages) <= max_messages:
        return list(messages)
    head_end = 0
    while head_end < len(messages) and messages[head_end].get("role") == "system":
        head_end += 1
    head = [dict(item) for item in messages[:head_end]]
    remaining = messages[head_end:]
    keep = max(1, max_messages - len(head))
    tail = [dict(item) for item in remaining[-keep:]]
    # Never start the truncated tail with an orphaned tool message whose
    # preceding assistant(tool_calls) message was sliced off.
    while tail and tail[0].get("role") == "tool":
        tail.pop(0)
    return head + tail


_CANCELLED = object()


async def _await_cancellable(coro: Awaitable[Any], cancelled: asyncio.Event | None) -> Any:
    if cancelled is None:
        return await coro
    if cancelled.is_set():
        # Close coroutine cleanly without scheduling it.
        close = getattr(coro, "close", None)
        if callable(close):
            close()
        return _CANCELLED
    work_task = asyncio.ensure_future(coro)
    cancel_task = asyncio.create_task(cancelled.wait())
    try:
        done, _pending = await asyncio.wait(
            {work_task, cancel_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if cancel_task in done and cancelled.is_set():
            work_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, BaseException):
                await work_task
            return _CANCELLED
        return work_task.result()
    finally:
        cancel_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await cancel_task
        if not work_task.done():
            work_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, BaseException):
                await work_task


def _normalize_openai_base_url(raw_url: str | None) -> str | None:
    if not raw_url:
        return None
    cleaned = raw_url.rstrip("/")
    suffix = "/chat/completions"
    if cleaned.endswith(suffix):
        return cleaned[: -len(suffix)]
    return cleaned


def _accumulate_usage(
    total: dict[str, int] | None,
    raw_usage: Any,
    *,
    poisoned: bool = False,
) -> tuple[dict[str, int] | None, bool]:
    if poisoned:
        return None, True
    if raw_usage is None:
        return None, True
    prompt_tokens = getattr(raw_usage, "prompt_tokens", None)
    completion_tokens = getattr(raw_usage, "completion_tokens", None)
    total_tokens = getattr(raw_usage, "total_tokens", None)
    if all(value is None for value in (prompt_tokens, completion_tokens, total_tokens)):
        return None, True
    merged = dict(total) if total is not None else {}
    for key, value in (
        ("prompt_tokens", prompt_tokens),
        ("completion_tokens", completion_tokens),
        ("total_tokens", total_tokens),
    ):
        if isinstance(value, int) and not isinstance(value, bool):
            merged[key] = merged.get(key, 0) + value
    if not merged:
        return None, True
    return merged, False


async def _stream_completion(client, request, emit):
    """Forward content deltas and let the OpenAI SDK assemble fragmented tool calls."""
    from openai import APIStatusError

    emitted = False
    try:
        async with client.chat.completions.stream(**request, stream_options={"include_usage": True}) as stream:
            async for event in stream:
                if event.type == "content.delta" and event.delta:
                    emitted = True
                    content = {"type": "text", "text": event.delta}
                    await emit({"sessionUpdate": "agent_message_chunk", "content": content})
            return await stream.get_final_completion(), emitted
    except APIStatusError as exc:
        if emitted or exc.status_code not in (400, 422, 501):
            raise
        # Compatibility for endpoints rejecting streaming or stream_options before generation.
        return await client.chat.completions.create(**request), False


class LiteAgentCore:
    """Lightweight OpenAI-compatible ReAct loop with zero openjiuwen dependency."""

    def __init__(self, config: LiteAgentCoreConfig, *, client: Any | None = None) -> None:
        self.config = config
        self._client = client
        self._owns_client = client is None

    def _get_client(self) -> Any:
        if self._client is None:
            from openai import AsyncOpenAI

            self._client = AsyncOpenAI(
                api_key=self.config.api_key or "not-configured",
                base_url=_normalize_openai_base_url(self.config.base_url),
                timeout=self.config.timeout_sec,
            )
            self._owns_client = True
        return self._client

    async def aclose(self) -> None:
        """Close the owned AsyncOpenAI client if one was lazily created."""
        if self._client is not None and self._owns_client:
            close = getattr(self._client, "close", None)
            if callable(close):
                res = close()
                if asyncio.iscoroutine(res):
                    await res
            self._client = None

    async def run_turn(
        self,
        messages: Sequence[dict[str, Any]],
        *,
        tools: Sequence[ToolDefinition] = (),
        execute_tool: ToolExecutorFn | None = None,
        on_event: EmitEventFn | None = None,
        request_permission: PermissionCallbackFn | None = None,
        max_turns: int | None = None,
        cancelled: asyncio.Event | None = None,
    ) -> CoreTurnResult:
        """Execute up to max_turns model/tool iterations over the provided message list."""
        history = _truncate_history(messages, self.config.max_history_messages)
        if not history or history[0].get("role") != "system":
            history.insert(0, {"role": "system", "content": self.config.system_prompt})
        openai_tools = [tool.to_openai_tool() for tool in tools]
        tool_map = {tool.name: tool for tool in tools}
        limit = max_turns if max_turns is not None else self.config.max_turns
        client = self._get_client()
        usage_total: dict[str, int] | None = None
        usage_poisoned = False

        for _ in range(max(1, limit)):
            if cancelled is not None and cancelled.is_set():
                return CoreTurnResult("", "cancelled", usage_total, history)
            request_kwargs: dict[str, Any] = {
                "model": self.config.model,
                "messages": history,
            }
            if openai_tools:
                request_kwargs["tools"] = openai_tools
            if self.config.temperature is not None:
                request_kwargs["temperature"] = self.config.temperature
            streaming = self.config.stream and on_event is not None
            completion = (
                _stream_completion(client, request_kwargs, on_event)
                if streaming
                else client.chat.completions.create(**request_kwargs)
            )
            outcome = await _await_cancellable(completion, cancelled)
            if outcome is _CANCELLED:
                return CoreTurnResult("", "cancelled", usage_total, history)
            if streaming:
                response, emitted = outcome
            else:
                response, emitted = outcome, False
            usage_total, usage_poisoned = _accumulate_usage(
                usage_total,
                getattr(response, "usage", None),
                poisoned=usage_poisoned,
            )
            choices = getattr(response, "choices", None) or []
            if not choices:
                return CoreTurnResult("", "error", usage_total, history)
            msg = choices[0].message
            text = getattr(msg, "content", None) or ""
            tool_calls = getattr(msg, "tool_calls", None) or []
            if not tool_calls:
                history.append({"role": "assistant", "content": text})
                if on_event is not None and text and not emitted:
                    await on_event({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}})
                return CoreTurnResult(text, "end_turn", usage_total, history)

            turn_start_len = len(history)
            assistant_entry: dict[str, Any] = {
                "role": "assistant",
                "content": text,
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                    }
                    for tc in tool_calls
                ],
            }
            history.append(assistant_entry)
            if on_event is not None and text and not emitted:
                await on_event({"sessionUpdate": "thought", "content": {"type": "text", "text": text}})

            for tc in tool_calls:
                if cancelled is not None and cancelled.is_set():
                    del history[turn_start_len:]
                    return CoreTurnResult("", "cancelled", usage_total, history)
                name = str(tc.function.name)
                try:
                    raw_args = json.loads(tc.function.arguments or "{}")
                except json.JSONDecodeError:
                    raw_args = None
                if not isinstance(raw_args, Mapping):
                    result_text = json.dumps({"error": f"Tool {name} arguments must be a JSON object"})
                    history.append({"role": "tool", "tool_call_id": tc.id, "content": result_text})
                    if on_event is not None:
                        await on_event({"sessionUpdate": "tool_call_update", "title": name, "content": result_text})
                    continue
                args = raw_args
                if on_event is not None:
                    await on_event({"sessionUpdate": "tool_call", "title": name, "rawInput": dict(args)})
                tool_def = tool_map.get(name)
                if request_permission is not None and tool_def is not None and not tool_def.read_only:
                    try:
                        allowed = await _await_cancellable(request_permission(name, args), cancelled)
                    except asyncio.CancelledError:
                        del history[turn_start_len:]
                        return CoreTurnResult("", "cancelled", usage_total, history)
                    if allowed is _CANCELLED:
                        del history[turn_start_len:]
                        return CoreTurnResult("", "cancelled", usage_total, history)
                    if not allowed:
                        result_text = json.dumps({"status": "permission_denied", "tool": name})
                        history.append({"role": "tool", "tool_call_id": tc.id, "content": result_text})
                        if on_event is not None:
                            await on_event({"sessionUpdate": "tool_call_update", "title": name, "content": result_text})
                        continue
                if execute_tool is None:
                    result_text = json.dumps({"error": f"Tool executor unavailable for {name}"})
                else:
                    try:
                        tool_res = await _await_cancellable(execute_tool(name, args), cancelled)
                        if tool_res is _CANCELLED:
                            del history[turn_start_len:]
                            return CoreTurnResult("", "cancelled", usage_total, history)
                        result_text = tool_res
                    except asyncio.CancelledError:
                        del history[turn_start_len:]
                        return CoreTurnResult("", "cancelled", usage_total, history)
                    except Exception as exc:
                        result_text = json.dumps({"error": str(exc)})
                history.append({"role": "tool", "tool_call_id": tc.id, "content": result_text})
                if on_event is not None:
                    await on_event({"sessionUpdate": "tool_call_update", "title": name, "content": result_text})

                receipt = _approval_receipt(name, result_text)
                if receipt:
                    # End immediately, even if a parallel completion also suggested more calls.
                    assistant_entry["tool_calls"] = assistant_entry["tool_calls"][: len(history) - turn_start_len - 1]
                    history.append({"role": "assistant", "content": receipt})
                    if on_event:
                        await on_event(
                            {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": receipt}}
                        )
                    return CoreTurnResult(receipt, "end_turn", usage_total, history)

        return CoreTurnResult("", "max_turns", usage_total, history)
