# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bridge Co-RSI's metered BoundModel into openjiuwen's Model interface and chat helpers."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import yaml
from openjiuwen.core.foundation.llm import (
    AssistantMessage,
    AssistantMessageChunk,
    BaseMessage,
    Model,
    ModelRequestConfig,
    ToolCall,
    UsageMetadata,
)
from openjiuwen.core.foundation.tool import ToolInfo

from corsi.contracts.benchmark import AdapterError

ChatCallable = Callable[[list[dict[str, str]]], Awaitable[str]]

_FENCED_BRACES = re.compile(r"```(?:json|yaml|yml)?\s*(\{[\s\S]*?\})\s*```", re.IGNORECASE)
_BRACES = re.compile(r"\{[\s\S]*\}")
_CUT_MARKER = "\n...[{omitted} characters cut]...\n"
_TRANSIENT_HINTS = (
    "timeout",
    "timed out",
    "rate limit",
    "429",
    "502",
    "503",
    "504",
    "temporarily unavailable",
    "connection reset",
    "overloaded",
)


def one_line(value: Any) -> str:
    """Collapse internal whitespace to single spaces."""
    return " ".join(str(value or "").split())


def clip_marker(text: str, limit: int) -> str:
    """Cut ``text`` to at most ``limit`` characters, keeping 2/3 start and 1/3 end."""
    if len(text) <= limit:
        return text
    marker_sample = _CUT_MARKER.format(omitted=len(text))
    room = limit - len(marker_sample)
    if room <= 0:
        return text[:limit]
    head = (room * 2) // 3
    tail = room - head
    omitted = len(text) - head - tail
    if tail <= 0:
        return text[:head] + _CUT_MARKER.format(omitted=omitted)
    tail_start = len(text) - tail
    return text[:head] + _CUT_MARKER.format(omitted=omitted) + text[tail_start:]


def error_message(exc: BaseException) -> str:
    """Format an exception message for logs/records, redacting API keys and bearer tokens."""
    message = str(exc).strip() or type(exc).__name__
    message = re.sub(r"(?i)\bsk-[A-Za-z0-9._-]{8,}", "[redacted]", message)
    message = re.sub(r"(?i)(api[_-]?key\s*[=:]\s*)\S+", r"\1[redacted]", message)
    message = re.sub(r"(?i)(authorization\s*:\s*bearer\s+)\S+", r"\1[redacted]", message)
    return message[:2_000]


def parse_reply_mapping(text: str) -> dict[str, Any]:
    """Parse one JSON/YAML mapping from a model reply, handling fenced JSON and embedded quotes."""
    stripped = text.strip()
    json_fence = re.match(r"```json\s+", stripped, re.IGNORECASE)
    if json_fence:
        start = json_fence.end()
        payload = stripped[start:]
        parsed, end = json.JSONDecoder().raw_decode(payload)
        if payload[end:].strip() != "```" or not isinstance(parsed, dict):
            raise ValueError("agent response must contain one JSON mapping")
        return parsed
    yaml_fence = re.search(r"```(?:yaml|yml)\s*([\s\S]*?)\s*```", stripped, re.IGNORECASE)
    any_json_fence = re.search(r"```json\s*([\s\S]*?)\s*```", stripped, re.IGNORECASE)
    fence = yaml_fence or any_json_fence
    if fence:
        parsed = yaml.safe_load(fence.group(1)) or {}
    elif _BRACES.search(stripped):
        fenced = _FENCED_BRACES.search(stripped)
        match = _BRACES.search(stripped)
        raw_json = fenced.group(1) if fenced else (match.group(0) if match else "{}")
        parsed = json.loads(raw_json)
    else:
        parsed = yaml.safe_load(stripped) or {}
    if not isinstance(parsed, dict):
        raise ValueError("agent response must be a YAML/JSON mapping")
    return parsed


def _coerce_tool_calls(raw: Any) -> list[ToolCall] | None:
    if not raw:
        return None
    calls: list[ToolCall] = []
    for index, item in enumerate(raw):
        if isinstance(item, ToolCall):
            calls.append(item)
            continue
        if isinstance(item, dict):
            fn = item.get("function") if isinstance(item.get("function"), dict) else {}
            name = str(item.get("name") or fn.get("name") or "")
            args = item.get("arguments")
            if args is None:
                args = fn.get("arguments", "{}")
            if not isinstance(args, str):
                args = json.dumps(args, ensure_ascii=False)
            calls.append(
                ToolCall(
                    id=str(item.get("id") or f"call_{index + 1}"),
                    type=str(item.get("type") or "function"),
                    name=name,
                    arguments=args,
                )
            )
    return calls or None


def _coerce_assistant_message(response: Any) -> AssistantMessage:
    if isinstance(response, AssistantMessage):
        return response
    if isinstance(response, dict):
        return AssistantMessage(
            content=str(response.get("content") or ""),
            tool_calls=_coerce_tool_calls(response.get("tool_calls")),
            reasoning_content=response.get("reasoning_content"),
        )
    if isinstance(response, str):
        return AssistantMessage(content=response)
    content = str(getattr(response, "content", "") or "")
    tool_calls = _coerce_tool_calls(getattr(response, "tool_calls", None))
    reasoning = getattr(response, "reasoning_content", None)
    usage = getattr(response, "usage_metadata", None)
    if not isinstance(usage, UsageMetadata):
        usage = None
    return AssistantMessage(
        content=content,
        tool_calls=tool_calls,
        reasoning_content=reasoning,
        usage_metadata=usage,
    )


_PLACEHOLDER_MODEL_NAMES = frozenset({"environment-selected-agent", "corsi-bound-model"})


def _bound_model_name(bound_model: Any) -> str:
    inner = getattr(bound_model, "_model", None)
    client = getattr(inner, "client", None)
    candidates = (
        client,
        getattr(client, "model", None),
        bound_model,
        inner,
        getattr(inner, "model", None),
    )
    for obj in candidates:
        if obj is None:
            continue
        for attr in ("model_name", "model"):
            val = getattr(obj, attr, None)
            if isinstance(val, str):
                cleaned = val.strip()
                if cleaned and cleaned not in _PLACEHOLDER_MODEL_NAMES:
                    return cleaned
    return "corsi-bound-model"


class BoundOpenJiuwenModel(Model):
    """Adapter exposing Co-RSI's metered ``BoundModel`` as an ``openjiuwen.core.foundation.llm.Model``."""

    def __init__(self, bound_model: Any, *, model_name: str | None = None) -> None:
        # Intentionally do not call Model.__init__ (which constructs a raw SDK client).
        resolved_name = model_name or _bound_model_name(bound_model)
        self.model_client_config = None
        self.model_config = ModelRequestConfig(model=resolved_name)
        self._client = None
        self._bound = bound_model

    async def invoke(
        self,
        messages: str | list[BaseMessage] | list[dict],
        *,
        tools: list[ToolInfo] | list[dict] | None = None,
        temperature: float | None = None,
        top_p: float | None = None,
        max_tokens: int | None = None,
        stop: str | None = None,
        model: str | None = None,
        output_parser: Any = None,
        timeout: float | None = None,
        **kwargs: Any,
    ) -> AssistantMessage:
        call_kwargs: dict[str, Any] = {"messages": messages}
        if tools is not None:
            call_kwargs["tools"] = tools
        if temperature is not None:
            call_kwargs["temperature"] = temperature
        if top_p is not None:
            call_kwargs["top_p"] = top_p
        if max_tokens is not None:
            call_kwargs["max_tokens"] = max_tokens
        if stop is not None:
            call_kwargs["stop"] = stop
        if model is not None and model not in _PLACEHOLDER_MODEL_NAMES:
            call_kwargs["model"] = model
        if timeout is not None:
            call_kwargs["timeout"] = timeout
        if output_parser is not None:
            call_kwargs["output_parser"] = output_parser
        call_kwargs.update(kwargs)
        result = await self._bound.invoke(**call_kwargs)
        return _coerce_assistant_message(result)

    async def stream(
        self,
        messages: str | list[BaseMessage] | list[dict],
        *,
        tools: list[ToolInfo] | list[dict] | None = None,
        temperature: float | None = None,
        top_p: float | None = None,
        max_tokens: int | None = None,
        stop: str | None = None,
        model: str | None = None,
        output_parser: Any = None,
        timeout: float | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[AssistantMessageChunk]:
        stream_fn = getattr(self._bound, "stream", None)
        call_kwargs: dict[str, Any] = {"messages": messages}
        if tools is not None:
            call_kwargs["tools"] = tools
        if temperature is not None:
            call_kwargs["temperature"] = temperature
        if top_p is not None:
            call_kwargs["top_p"] = top_p
        if max_tokens is not None:
            call_kwargs["max_tokens"] = max_tokens
        if stop is not None:
            call_kwargs["stop"] = stop
        if model is not None and model not in _PLACEHOLDER_MODEL_NAMES:
            call_kwargs["model"] = model
        if timeout is not None:
            call_kwargs["timeout"] = timeout
        if output_parser is not None:
            call_kwargs["output_parser"] = output_parser
        call_kwargs.update(kwargs)
        if callable(stream_fn):
            async for chunk in stream_fn(**call_kwargs):
                if isinstance(chunk, AssistantMessageChunk):
                    yield chunk
                else:
                    msg = _coerce_assistant_message(chunk)
                    yield AssistantMessageChunk(
                        content=msg.content,
                        tool_calls=msg.tool_calls,
                        reasoning_content=msg.reasoning_content,
                        usage_metadata=msg.usage_metadata,
                    )
            return
        msg = await self.invoke(
            messages,
            tools=tools,
            temperature=temperature,
            top_p=top_p,
            max_tokens=max_tokens,
            stop=stop,
            model=model,
            output_parser=output_parser,
            timeout=timeout,
            **kwargs,
        )
        yield AssistantMessageChunk(
            content=msg.content,
            tool_calls=msg.tool_calls,
            reasoning_content=msg.reasoning_content,
            usage_metadata=msg.usage_metadata,
        )


class BoundChatModel:
    """Single-turn text chat callable backed by ``BoundOpenJiuwenModel``."""

    def __init__(self, model: BoundOpenJiuwenModel) -> None:
        self._model = model

    async def __call__(self, messages: list[dict[str, str]]) -> str:
        response = await self._model.invoke(messages=messages, tools=None)
        return str(response.content or "")


def _is_transient(exc: BaseException) -> bool:
    if isinstance(exc, AdapterError):
        return bool(exc.retryable)
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError)):
        return True
    lowered = str(exc).lower()
    return any(hint in lowered for hint in _TRANSIENT_HINTS)


async def call_chat_model(
    chat: ChatCallable,
    messages: list[dict[str, str]],
    *,
    stage: str = "",
    operation_name: str = "chat",
    max_retries: int = 3,
    retry_delay: float = 0.25,
) -> str:
    """Invoke ``chat`` retrying transient transport failures and empty replies."""
    _ = stage
    attempts = max(1, int(max_retries) + 1)
    last_error: BaseException | None = None
    for attempt in range(1, attempts + 1):
        try:
            reply = await chat(messages)
        except BaseException as exc:
            if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt)):
                raise
            last_error = exc
            if attempt >= attempts or not _is_transient(exc):
                raise
            await asyncio.sleep(retry_delay * attempt)
            continue
        text = str(reply or "")
        if text.strip():
            return text
        last_error = ValueError(f"{operation_name} returned an empty reply")
        if attempt >= attempts:
            raise last_error
    if last_error is not None:
        raise last_error
    raise ValueError(f"{operation_name} returned an empty reply")
