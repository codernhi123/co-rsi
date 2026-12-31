# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Importable agent-core client configuration; secrets are resolved only in workers."""

import json
import math
import os
from types import SimpleNamespace


class _UsageMetadata:
    """Minimal usage_metadata container compatible with agent_core_meter."""

    def __init__(self, *, input_tokens: int | None, output_tokens: int | None) -> None:
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens

    def model_dump(self, *, exclude_unset: bool = False) -> dict[str, int]:
        del exclude_unset
        out: dict[str, int] = {}
        if self.input_tokens is not None:
            out["input_tokens"] = self.input_tokens
        if self.output_tokens is not None:
            out["output_tokens"] = self.output_tokens
        return out


class _OpenAICompatFallbackModel:
    """Zero-openjiuwen AsyncOpenAI fallback used when the optional openjiuwen extra is absent."""

    def __init__(
        self,
        *,
        model: str,
        api_base: str,
        api_key: str,
        timeout: float,
        max_tokens: int | None,
        temperature: float | None,
        reasoning: dict | None = None,
    ) -> None:
        self._model_name = model
        self._api_base = api_base
        self._api_key = api_key
        self._timeout = timeout
        self._max_tokens = max_tokens
        self._temperature = temperature
        self._reasoning = reasoning
        self._client = None

    async def invoke(self, *, messages, **kwargs):
        req: dict = {
            "model": self._model_name,
            "messages": messages,
            **kwargs,
        }
        if self._max_tokens is not None:
            req.setdefault("max_tokens", self._max_tokens)
        if self._temperature is not None:
            req.setdefault("temperature", self._temperature)
        if self._reasoning is not None:
            effort = self._reasoning.get("effort")
            if effort is not None:
                req.setdefault("reasoning_effort", effort)
        if self._client is not None:
            resp = await self._client.chat.completions.create(**req)
        else:
            from openai import AsyncOpenAI

            client = AsyncOpenAI(
                api_key=self._api_key,
                base_url=self._api_base,
                timeout=self._timeout,
                max_retries=0,
            )
            try:
                resp = await client.chat.completions.create(**req)
            finally:
                await client.close()
        choices = getattr(resp, "choices", None) or ()
        msg = getattr(choices[0], "message", None) if choices else None
        content = getattr(msg, "content", "") if msg is not None else ""
        tool_calls = getattr(msg, "tool_calls", None) if msg is not None else None
        reasoning_content = getattr(msg, "reasoning_content", None) if msg is not None else None
        usage = getattr(resp, "usage", None)
        inp = getattr(usage, "prompt_tokens", None) if usage is not None else None
        out = getattr(usage, "completion_tokens", None) if usage is not None else None
        usage_meta = (
            _UsageMetadata(
                input_tokens=inp if type(inp) is int else None,
                output_tokens=out if type(out) is int else None,
            )
            if usage is not None
            else None
        )
        return SimpleNamespace(
            content=content or "",
            tool_calls=tool_calls,
            reasoning_content=reasoning_content,
            usage=usage,
            usage_metadata=usage_meta,
            response_model=getattr(resp, "model", None) or self._model_name,
        )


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
        raw_args = item.get("arguments")
        if raw_args is None:
            raw_args = function.get("arguments")
        if isinstance(raw_args, (dict, list)):
            args_str = json.dumps(raw_args, ensure_ascii=False)
        elif raw_args is None:
            args_str = ""
        else:
            args_str = str(raw_args)
        adapted.append(
            ToolCall(
                id=str(item.get("id") or ""),
                type=str(item.get("type") or "function"),
                name=str(item.get("name") or function.get("name") or ""),
                arguments=args_str,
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
        if role not in ("system", "user", "assistant", "tool"):
            raise KeyError(role)
        if "content" not in message:
            if role == "assistant" and message.get("tool_calls"):
                raw_content = ""
            else:
                raise KeyError("content")
        else:
            raw_content = message.get("content")
        content = "" if raw_content is None else raw_content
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
        else:
            typed_messages.append(ToolMessage(content=content, tool_call_id=str(message.get("tool_call_id") or "")))
    return typed_messages


def _raise_if_transient(exc):
    from corsi.contracts.benchmark import AdapterError

    cause, seen = exc, set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        status = getattr(cause, "status_code", None)
        type_name = type(cause).__name__
        is_int_status = isinstance(status, int) and not isinstance(status, bool)
        transient = (
            isinstance(cause, (TimeoutError, ConnectionError, OSError))
            or type_name in ("APITimeoutError", "APIConnectionError", "RemoteProtocolError")
            or (is_int_status and (status in (408, 429) or 500 <= status < 600))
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
                "api_base_env": None,
                "timeout": 30,
                "max_tokens": 4096,
                "temperature": None,
                "reasoning": None,
                "context_window": None,
            },
            ("client_provider", "api_key_env"),
        )
        for key in ("client_provider", "api_key_env"):
            text(result[key], key)
        if not result["api_key_env"].isidentifier():
            raise ConfigurationError("api_key_env", "Expected an environment variable name")
        has_model = result["model"] is not None
        has_model_env = result["model_env"] is not None
        if has_model == has_model_env:
            raise ConfigurationError("model", "Specify either model or model_env")
        if has_model:
            text(result["model"], "model")
            result.pop("model_env", None)
        else:
            text(result["model_env"], "model_env")
            if not result["model_env"].isidentifier():
                raise ConfigurationError("model_env", "Expected an environment variable name")
            result.pop("model", None)
        has_base = result["api_base"] is not None
        has_base_env = result["api_base_env"] is not None
        if has_base == has_base_env:
            raise ConfigurationError("api_base", "Specify either api_base or api_base_env")
        if has_base:
            _validate_api_base(result["api_base"], "api_base")
            result.pop("api_base_env", None)
        else:
            text(result["api_base_env"], "api_base_env")
            if not result["api_base_env"].isidentifier():
                raise ConfigurationError("api_base_env", "Expected an environment variable name")
            result.pop("api_base", None)
        number(result["timeout"], "timeout")
        if result["max_tokens"] is not None:
            integer(result["max_tokens"], "max_tokens", 1)
        if result["temperature"] is not None:
            number(result["temperature"], "temperature", inclusive=True)
        if result["reasoning"] is None:
            result.pop("reasoning", None)
        elif not isinstance(result["reasoning"], dict):
            raise ConfigurationError("reasoning", "Expected a reasoning configuration mapping")
        if result["context_window"] is None:
            result.pop("context_window", None)
        else:
            integer(result["context_window"], "context_window", 1)
        return result

    def __init__(
        self,
        *,
        client_provider,
        api_key_env,
        model=None,
        model_env=None,
        api_base=None,
        api_base_env=None,
        timeout=30,
        max_tokens=4096,
        temperature=None,
        reasoning=None,
        context_window=None,
    ):
        resolved_model = model if model is not None else os.environ.get(model_env or "")
        if not isinstance(resolved_model, str) or not resolved_model.strip():
            if model is not None:
                raise ValueError("AgentCoreClient model must be a non-empty string")
            raise ValueError(f"Missing model name from environment variable {model_env!r}")
        resolved_model = resolved_model.strip()
        resolved_base = api_base if api_base is not None else os.environ.get(api_base_env or "")
        if not isinstance(resolved_base, str) or not resolved_base.strip():
            if api_base is not None:
                raise ValueError("AgentCoreClient api_base must be a non-empty string")
            raise ValueError(f"Missing API base URL from environment variable {api_base_env!r}")
        resolved_base = _validate_api_base(resolved_base.strip(), "api_base")
        self.model_name = resolved_model
        self.context_window = context_window
        try:
            from openjiuwen.core.foundation.llm import Model, ModelClientConfig, ModelRequestConfig
        except ImportError:
            self.model = _OpenAICompatFallbackModel(
                model=resolved_model,
                api_base=resolved_base,
                api_key=os.environ[api_key_env],
                timeout=timeout,
                max_tokens=max_tokens,
                temperature=temperature,
                reasoning=reasoning,
            )
            return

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
        if kwargs.get("model") in ("environment-selected-agent", ""):
            kwargs.pop("model", None)
        try:
            if isinstance(self.model, _OpenAICompatFallbackModel):
                allowed_roles = ("system", "user", "assistant", "tool")
                normalized = []
                for message in messages:
                    role = message.get("role")
                    if role not in allowed_roles:
                        raise KeyError(role)
                    if "content" not in message:
                        if role == "assistant" and message.get("tool_calls"):
                            normalized.append({**message, "content": ""})
                            continue
                        raise KeyError("content")
                    normalized.append(dict(message))
                return await self.model.invoke(messages=normalized, **kwargs)
            typed_messages = _adapt_messages(messages)
            return await self.model.invoke(messages=typed_messages, **kwargs)
        except Exception as exc:
            _raise_if_transient(exc)
            raise
