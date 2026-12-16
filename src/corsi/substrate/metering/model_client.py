# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Importable agent-core client configuration; secrets are resolved only in workers."""

import math
import os


def _extract_retry_after(cause):
    raw = getattr(cause, "retry_after", None)
    if raw is None:
        headers = getattr(cause, "headers", None)
        if headers is None:
            response = getattr(cause, "response", None)
            headers = getattr(response, "headers", None) if response is not None else None
        if hasattr(headers, "items"):
            for key, value in headers.items():
                if str(key).lower() == "retry-after":
                    raw = value
                    break
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = float(raw)
        return val if val > 0 and math.isfinite(val) else None
    if isinstance(raw, str):
        try:
            val = float(raw.strip())
        except ValueError:
            return None
        return val if val > 0 and math.isfinite(val) else None
    return None


def _adapt_tool_calls(raw_calls):
    from openjiuwen.core.foundation.llm import ToolCall

    if raw_calls is None:
        return None
    adapted = []
    for item in raw_calls:
        if isinstance(item, ToolCall):
            adapted.append(item)
            continue
        if not isinstance(item, dict):
            raise TypeError(f"Expected ToolCall or dict, got {type(item).__name__}")
        function = item.get("function") if isinstance(item.get("function"), dict) else {}
        adapted.append(
            ToolCall(
                id=str(item.get("id") or ""),
                type=str(item.get("type") or "function"),
                name=str(item.get("name") or function.get("name") or ""),
                arguments=str(item.get("arguments") or function.get("arguments") or ""),
            )
        )
    return adapted


def _adapt_messages(messages):
    from openjiuwen.core.foundation.llm import AssistantMessage, BaseMessage, SystemMessage, ToolMessage, UserMessage

    typed_messages = []
    for message in messages:
        if isinstance(message, BaseMessage):
            typed_messages.append(message)
            continue
        role = message.get("role")
        content = message.get("content", "")
        if role == "system":
            typed_messages.append(SystemMessage(content=content))
        elif role == "user":
            typed_messages.append(UserMessage(content=content))
        elif role == "assistant":
            extra = {}
            if "tool_calls" in message:
                extra["tool_calls"] = _adapt_tool_calls(message.get("tool_calls"))
            if message.get("reasoning_content") is not None:
                extra["reasoning_content"] = message.get("reasoning_content")
            typed_messages.append(AssistantMessage(content=content, **extra))
        elif role == "tool":
            typed_messages.append(ToolMessage(content=content, tool_call_id=str(message.get("tool_call_id") or "")))
        else:
            raise KeyError(role)
    return typed_messages


def _raise_if_transient(exc):
    from corsi.contracts.benchmark import AdapterError

    cause, seen = exc, set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        status = getattr(cause, "status_code", None)
        is_int_status = isinstance(status, int) and not isinstance(status, bool)
        transient = isinstance(cause, (TimeoutError, ConnectionError)) or (
            is_int_status and (status in (408, 429) or 500 <= status < 600)
        )
        if transient:
            facts = {}
            if is_int_status:
                facts["http_status"] = status
                facts["rate_limited"] = status == 429
            wait = _extract_retry_after(cause)
            failure = AdapterError(
                f"Transient model failure: {type(cause).__name__}",
                retryable=True,
                wait=wait if wait is not None else 0,
                facts=facts,
            )
            if is_int_status:
                failure.status_code = status
                failure.http_status = status
                failure.rate_limited = status == 429
            failure.usage_metadata = getattr(exc, "usage_metadata", None)
            failure.response_model = getattr(exc, "response_model", None)
            raise failure from exc
        cause = cause.__cause__ or getattr(cause, "cause", None) or cause.__context__


def _validate_api_base(value, field="api_base"):
    from urllib.parse import urlsplit

    from corsi.substrate.configuration import ConfigurationError, text

    text(value, field)
    url = urlsplit(value)
    url_error = "Expected an HTTP service URL without credentials"
    if url.scheme not in ("http", "https") or not url.hostname:
        raise ConfigurationError(field, url_error)
    if url.username or url.password:
        raise ConfigurationError(field, url_error)
    if url.query or url.fragment:
        raise ConfigurationError(field, url_error)
    return value


class AgentCoreClient:
    metering = "external"
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        from corsi.substrate.configuration import ConfigurationError, fields, integer, number, text

        result = fields(
            config,
            {
                "model": None,
                "model_env": None,
                "api_base": None,
                "base_url_env": None,
                "timeout": 30,
                "max_tokens": 4096,
                "temperature": None,
                "reasoning": None,
                "context_window": None,
            },
            ("client_provider", "api_key_env"),
        )
        for key in ("client_provider", "api_key_env"):
            text(result.get(key), key)
        if not result.get("api_key_env").isidentifier():
            raise ConfigurationError("api_key_env", "Expected an environment variable name")
        has_model = result.get("model") is not None
        has_model_env = result.get("model_env") is not None
        if has_model == has_model_env:
            raise ConfigurationError("model", "Specify exactly one of model or model_env")
        if has_model:
            text(result.get("model"), "model")
            result.pop("model_env", None)
        else:
            text(result.get("model_env"), "model_env")
            if not result.get("model_env").isidentifier():
                raise ConfigurationError("model_env", "Expected an environment variable name")
            result.pop("model", None)
        has_base = result.get("api_base") is not None
        has_base_env = result.get("base_url_env") is not None
        if has_base == has_base_env:
            raise ConfigurationError("api_base", "Specify exactly one of api_base or base_url_env")
        if has_base:
            _validate_api_base(result.get("api_base"), "api_base")
            result.pop("base_url_env", None)
        else:
            text(result.get("base_url_env"), "base_url_env")
            if not result.get("base_url_env").isidentifier():
                raise ConfigurationError("base_url_env", "Expected an environment variable name")
            result.pop("api_base", None)
        number(result.get("timeout"), "timeout")
        integer(result.get("max_tokens"), "max_tokens", 1)
        if result.get("temperature") is not None:
            number(result.get("temperature"), "temperature", inclusive=True)
        if result.get("reasoning") is None:
            result.pop("reasoning", None)
        elif not isinstance(result.get("reasoning"), dict):
            raise ConfigurationError("reasoning", "Expected a reasoning configuration mapping")
        if result.get("context_window") is None:
            result.pop("context_window", None)
        else:
            integer(result.get("context_window"), "context_window", 1)
        return result

    def __init__(
        self,
        *,
        client_provider,
        api_key_env,
        model=None,
        model_env=None,
        api_base=None,
        base_url_env=None,
        timeout=30,
        max_tokens=4096,
        temperature=None,
        reasoning=None,
        context_window=None,
    ):
        from openjiuwen.core.foundation.llm import Model, ModelClientConfig, ModelRequestConfig

        resolved_model = model if model is not None else os.environ.get(model_env or "")
        if not isinstance(resolved_model, str) or not resolved_model.strip():
            raise ValueError(f"Missing model name from environment variable {model_env!r}")
        resolved_model = resolved_model.strip()
        resolved_base = api_base if api_base is not None else os.environ.get(base_url_env or "")
        if not isinstance(resolved_base, str) or not resolved_base.strip():
            raise ValueError(f"Missing API base URL from environment variable {base_url_env!r}")
        resolved_base = _validate_api_base(resolved_base.strip(), "api_base")
        self.model_name = resolved_model
        request_kwargs = dict(model=resolved_model, max_tokens=max_tokens, temperature=temperature)
        if reasoning is not None:
            request_kwargs["reasoning"] = reasoning
        if context_window is not None:
            request_kwargs["context_window"] = context_window
        self.model = Model(
            ModelClientConfig(
                client_provider=client_provider,
                api_base=resolved_base,
                api_key=os.environ[api_key_env],
                timeout=timeout,
                max_retries=0,
                # Synchronous operators can run each request in a new event loop.
                use_shared_llm_http_client=False,
            ),
            ModelRequestConfig(**request_kwargs),
        )

    async def invoke(self, *, messages, **kwargs):
        if kwargs.get("model") in ("environment-selected-agent", "corsi-bound-model", ""):
            kwargs.pop("model", None)
        try:
            typed_messages = _adapt_messages(messages)
            return await self.model.invoke(messages=typed_messages, **kwargs)
        except Exception as exc:
            _raise_if_transient(exc)
            raise

    async def stream(self, *, messages, **kwargs):
        if kwargs.get("model") in ("environment-selected-agent", "corsi-bound-model", ""):
            kwargs.pop("model", None)
        try:
            typed_messages = _adapt_messages(messages)
            async for chunk in self.model.stream(messages=typed_messages, **kwargs):
                yield chunk
        except Exception as exc:
            _raise_if_transient(exc)
            raise
