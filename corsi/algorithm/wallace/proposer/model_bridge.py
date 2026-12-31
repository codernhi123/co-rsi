# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bridge Co-RSI's metered BoundModel into openjiuwen's Model interface and chat helpers."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import TYPE_CHECKING, Any

import yaml

from corsi.contracts.benchmark import AdapterError
from corsi.substrate.metering.llm_meter import BudgetExhausted
from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from

if TYPE_CHECKING:
    from openjiuwen.core.foundation.llm import (
        AssistantMessage,
        AssistantMessageChunk,
        BaseMessage,
    )
    from openjiuwen.core.foundation.tool import ToolInfo

_OPENJIUWEN_ERROR = "Wallace RSI proposer requires the optional openjiuwen extra: uv sync --extra openjiuwen"


def require_openjiuwen() -> None:
    """Raise a clear ImportError when the optional openjiuwen extra is not installed."""
    if "openjiuwen" in sys.modules:
        if sys.modules["openjiuwen"] is None:
            raise ImportError(_OPENJIUWEN_ERROR)
        return
    try:
        spec = importlib.util.find_spec("openjiuwen")
    except (ImportError, ValueError) as exc:
        raise ImportError(_OPENJIUWEN_ERROR) from exc
    if spec is None:
        raise ImportError(_OPENJIUWEN_ERROR)


def _openjiuwen_llm() -> tuple[Any, Any, Any, Any, Any]:
    require_openjiuwen()
    try:
        from openjiuwen.core.foundation.llm import (
            AssistantMessage,
            AssistantMessageChunk,
            ModelRequestConfig,
            ToolCall,
            UsageMetadata,
        )
    except ImportError as exc:
        raise ImportError(_OPENJIUWEN_ERROR) from exc
    return AssistantMessage, AssistantMessageChunk, ModelRequestConfig, ToolCall, UsageMetadata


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
    message = redact_text(message, secrets_from())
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


def _coerce_tool_calls(raw: Any) -> list[Any] | None:
    if not raw:
        return None
    _, _, _, tool_call_cls, _ = _openjiuwen_llm()
    calls: list[Any] = []
    for index, item in enumerate(raw):
        if isinstance(item, tool_call_cls):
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
                tool_call_cls(
                    id=str(item.get("id") or f"call_{index + 1}"),
                    type=str(item.get("type") or "function"),
                    name=name,
                    arguments=args,
                )
            )
            continue
        fn_obj = getattr(item, "function", None)
        attr_name = getattr(item, "name", None) or getattr(fn_obj, "name", None)
        if attr_name:
            attr_args = getattr(item, "arguments", None)
            if attr_args is None and fn_obj is not None:
                attr_args = getattr(fn_obj, "arguments", "{}")
            if attr_args is None:
                attr_args = "{}"
            if not isinstance(attr_args, str):
                attr_args = json.dumps(attr_args, ensure_ascii=False)
            calls.append(
                tool_call_cls(
                    id=str(getattr(item, "id", None) or f"call_{index + 1}"),
                    type=str(getattr(item, "type", None) or "function"),
                    name=str(attr_name),
                    arguments=attr_args,
                )
            )
    return calls or None


def _coerce_assistant_message(response: Any) -> Any:
    assistant_msg_cls, _, _, _, usage_meta_cls = _openjiuwen_llm()
    if isinstance(response, assistant_msg_cls):
        return response
    if isinstance(response, dict):
        return assistant_msg_cls(
            content=str(response.get("content") or ""),
            tool_calls=_coerce_tool_calls(response.get("tool_calls")),
            reasoning_content=response.get("reasoning_content"),
        )
    if isinstance(response, str):
        return assistant_msg_cls(content=response)
    content = str(getattr(response, "content", "") or "")
    tool_calls = _coerce_tool_calls(getattr(response, "tool_calls", None))
    reasoning = getattr(response, "reasoning_content", None)
    usage = getattr(response, "usage_metadata", None)
    if not isinstance(usage, usage_meta_cls):
        usage = None
    return assistant_msg_cls(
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


def _bound_context_window(bound_model: Any) -> int | None:
    inner = getattr(bound_model, "_model", None)
    inner_model = getattr(inner, "model", None)
    deep_model = getattr(inner_model, "model", None)
    clients = (getattr(inner, "client", None), getattr(bound_model, "client", None))
    candidates: list[Any] = [
        bound_model,
        getattr(bound_model, "model_config", None),
        inner,
        inner_model,
        getattr(inner_model, "model_config", None),
        deep_model,
        getattr(deep_model, "model_config", None),
    ]
    for client in clients:
        if client is not None:
            client_model = getattr(client, "model", None)
            candidates.extend((client, client_model, getattr(client_model, "model_config", None)))
    for obj in candidates:
        if obj is None:
            continue
        val = getattr(obj, "context_window", None)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return val
    return None


class BoundOpenJiuwenModel:
    """Provide the ReActAgent model interface through Co-RSI's metered BoundModel."""

    def __init__(self, bound_model: Any, *, model_name: str | None = None) -> None:
        _, _, model_request_config_cls, _, _ = _openjiuwen_llm()
        resolved_name = model_name or _bound_model_name(bound_model)
        resolved_window = _bound_context_window(bound_model)
        self.model_client_config = None
        req_kwargs: dict[str, Any] = {"model": resolved_name}
        if resolved_window is not None:
            req_kwargs["context_window"] = resolved_window
        self.model_config = model_request_config_cls(**req_kwargs)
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
        _ = max_tokens
        call_kwargs: dict[str, Any] = {"messages": messages}
        if tools is not None:
            call_kwargs["tools"] = tools
        if temperature is not None:
            call_kwargs["temperature"] = temperature
        if top_p is not None:
            call_kwargs["top_p"] = top_p
        if stop is not None:
            call_kwargs["stop"] = stop
        if model is not None and model not in _PLACEHOLDER_MODEL_NAMES:
            call_kwargs["model"] = model
        if timeout is not None:
            call_kwargs["timeout"] = timeout
        if output_parser is not None:
            call_kwargs["output_parser"] = output_parser
        for key, value in kwargs.items():
            if key not in ("max_tokens", "max_completion_tokens"):
                call_kwargs[key] = value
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
        _ = max_tokens
        stream_fn = getattr(self._bound, "stream", None)
        call_kwargs: dict[str, Any] = {"messages": messages}
        if tools is not None:
            call_kwargs["tools"] = tools
        if temperature is not None:
            call_kwargs["temperature"] = temperature
        if top_p is not None:
            call_kwargs["top_p"] = top_p
        if stop is not None:
            call_kwargs["stop"] = stop
        if model is not None and model not in _PLACEHOLDER_MODEL_NAMES:
            call_kwargs["model"] = model
        if timeout is not None:
            call_kwargs["timeout"] = timeout
        if output_parser is not None:
            call_kwargs["output_parser"] = output_parser
        for key, value in kwargs.items():
            if key not in ("max_tokens", "max_completion_tokens"):
                call_kwargs[key] = value
        inner = getattr(self._bound, "_model", None)
        underlying = getattr(inner, "model", None)
        if underlying is not None:
            can_stream = callable(stream_fn) and callable(getattr(underlying, "stream", None))
        else:
            can_stream = callable(stream_fn)
        _, assistant_chunk_cls, _, _, _ = _openjiuwen_llm()
        if can_stream:
            async for chunk in stream_fn(**call_kwargs):
                if isinstance(chunk, assistant_chunk_cls):
                    yield chunk
                else:
                    msg = _coerce_assistant_message(chunk)
                    yield assistant_chunk_cls(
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
        yield assistant_chunk_cls(
            content=msg.content,
            tool_calls=msg.tool_calls,
            reasoning_content=msg.reasoning_content,
            usage_metadata=msg.usage_metadata,
        )


class BoundChatModel:
    """Single-turn text chat callable backed by either ``BoundOpenJiuwenModel`` or a raw ``BoundModel``."""

    def __init__(self, model: Any) -> None:
        self._model = model

    async def __call__(self, messages: list[dict[str, str]]) -> str:
        if isinstance(self._model, BoundOpenJiuwenModel):
            response = await self._model.invoke(messages=messages, tools=None)
        else:
            response = await self._model.invoke(messages=messages)
        return str(getattr(response, "content", None) or "")


_MAX_RETRY_AFTER_SECONDS = 60.0
_RETRYABLE_STATUS_CODES = frozenset({408, 409, 429})


def _exception_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    seen: set[int] = set()
    curr: BaseException | None = exc
    while curr is not None and id(curr) not in seen:
        seen.add(id(curr))
        chain.append(curr)
        curr = curr.__cause__ or curr.__context__
    return chain


def _retry_delay_for(exc: BaseException, attempt: int, base_delay: float) -> float | None:
    chain = _exception_chain(exc)
    if any(isinstance(item, BudgetExhausted) for item in chain):
        return None
    if any("insufficient_quota" in str(item).lower() for item in chain):
        return None
    requested_wait: float | None = None
    retryable = isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError))
    for item in chain:
        if isinstance(item, AdapterError):
            if not item.retryable:
                return None
            retryable = True
        for attr in ("wait", "retry_after_seconds", "retry_after"):
            raw = getattr(item, attr, None)
            if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                val = float(raw)
                if val > _MAX_RETRY_AFTER_SECONDS:
                    return None
                if val > 0:
                    requested_wait = max(requested_wait or 0.0, val)
        status = getattr(item, "status_code", None)
        if status is None:
            status = getattr(item, "http_status", None)
        if isinstance(status, int) and not isinstance(status, bool):
            if status in _RETRYABLE_STATUS_CODES or status >= 500:
                retryable = True
            elif 400 <= status < 500:
                return None
        if any(hint in str(item).lower() for hint in _TRANSIENT_HINTS):
            retryable = True
    if not retryable:
        return None
    delay = base_delay * attempt
    if requested_wait is not None:
        delay = max(delay, requested_wait)
    return min(_MAX_RETRY_AFTER_SECONDS, delay)


def _is_transient(exc: BaseException) -> bool:
    return _retry_delay_for(exc, 1, 0.25) is not None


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
            delay = _retry_delay_for(exc, attempt, retry_delay)
            if attempt >= attempts or delay is None:
                raise
            await asyncio.sleep(delay)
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
