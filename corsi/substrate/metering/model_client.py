# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Importable agent-core client configuration; secrets are resolved only in workers."""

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
        max_tokens: int,
        temperature: float | None,
    ) -> None:
        self._model_name = model
        self._api_base = api_base
        self._api_key = api_key
        self._timeout = timeout
        self._max_tokens = max_tokens
        self._temperature = temperature
        self._client = None

    async def invoke(self, *, messages, **kwargs):
        req: dict = {
            "model": self._model_name,
            "messages": messages,
            "max_tokens": self._max_tokens,
            **kwargs,
        }
        if self._temperature is not None:
            req.setdefault("temperature", self._temperature)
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
        content = getattr(choices[0].message, "content", "") if choices else ""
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


class AgentCoreClient:
    metering = "external"
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        from urllib.parse import urlsplit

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
            },
            ("client_provider", "api_key_env"),
        )
        for key in ("client_provider", "api_key_env"):
            text(result[key], key)
        if not result["api_key_env"].isidentifier():
            raise ConfigurationError("api_key_env", "Expected an environment variable name")
        if result["model"] is None and result["model_env"] is None:
            raise ConfigurationError("model", "Specify either model or model_env")
        if result["model"] is not None:
            text(result["model"], "model")
        else:
            result.pop("model")
        if result["model_env"] is not None:
            text(result["model_env"], "model_env")
            if not result["model_env"].isidentifier():
                raise ConfigurationError("model_env", "Expected an environment variable name")
        else:
            result.pop("model_env")
        if result["api_base"] is None and result["api_base_env"] is None:
            raise ConfigurationError("api_base", "Specify either api_base or api_base_env")
        url_error = "Expected an HTTP service URL without credentials"
        if result["api_base"] is not None:
            text(result["api_base"], "api_base")
            url = urlsplit(result["api_base"])
            if url.scheme not in ("http", "https") or not url.hostname:
                raise ConfigurationError("api_base", url_error)
            if url.username or url.password:
                raise ConfigurationError("api_base", url_error)
            if url.query or url.fragment:
                raise ConfigurationError("api_base", url_error)
        else:
            result.pop("api_base")
        if result["api_base_env"] is not None:
            text(result["api_base_env"], "api_base_env")
            if not result["api_base_env"].isidentifier():
                raise ConfigurationError("api_base_env", "Expected an environment variable name")
        else:
            result.pop("api_base_env")
        number(result["timeout"], "timeout")
        integer(result["max_tokens"], "max_tokens", 1)
        if result["temperature"] is not None:
            number(result["temperature"], "temperature", inclusive=True)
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
    ):
        from urllib.parse import urlsplit

        resolved_model = os.environ[model_env] if model is None and model_env else model
        resolved_base = os.environ[api_base_env] if api_base is None and api_base_env else api_base
        if not resolved_model:
            raise ValueError("AgentCoreClient requires model or a populated model_env")
        if not resolved_base:
            raise ValueError("AgentCoreClient requires api_base or a populated api_base_env")
        parsed = urlsplit(resolved_base)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError("api_base must be an HTTP(S) URL without credentials")
        if parsed.username or parsed.password:
            raise ValueError("api_base must be an HTTP(S) URL without credentials")
        if parsed.query or parsed.fragment:
            raise ValueError("api_base must not contain query or fragment")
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
            )
            return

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
            ModelRequestConfig(model=resolved_model, max_tokens=max_tokens, temperature=temperature),
        )

    async def invoke(self, *, messages, **kwargs):
        allowed_roles = ("system", "user", "assistant")
        try:
            normalized = []
            for message in messages:
                role = message.get("role")
                if role not in allowed_roles:
                    raise KeyError(role)
                if "content" not in message:
                    raise KeyError("content")
                normalized.append({"role": role, "content": message.get("content")})
            if isinstance(self.model, _OpenAICompatFallbackModel):
                return await self.model.invoke(messages=normalized, **kwargs)
            from openjiuwen.core.foundation.llm import AssistantMessage, SystemMessage, UserMessage

            classes = {"system": SystemMessage, "user": UserMessage, "assistant": AssistantMessage}
            typed_messages = []
            for item in normalized:
                role = item.get("role")
                msg_cls = classes.get(role)
                if msg_cls is None:
                    raise KeyError(role)
                typed_messages.append(msg_cls(content=item.get("content")))
            return await self.model.invoke(messages=typed_messages, **kwargs)
        except Exception as exc:
            from corsi.contracts.benchmark import AdapterError

            cause, seen = exc, set()
            while cause is not None and id(cause) not in seen:
                seen.add(id(cause))
                status = getattr(cause, "status_code", None)
                type_name = type(cause).__name__
                transient = (
                    isinstance(cause, (TimeoutError, ConnectionError, OSError))
                    or type_name in ("APITimeoutError", "APIConnectionError", "RemoteProtocolError")
                    or (type(status) is int and (status in (408, 429) or 500 <= status < 600))
                )
                if transient:
                    facts = {}
                    if type(status) is int:
                        facts["http_status"] = status
                        facts["rate_limited"] = status == 429
                    wait = _extract_retry_after(cause)
                    failure = AdapterError(
                        f"Transient model failure: {type(cause).__name__}",
                        retryable=True,
                        wait=wait if wait is not None else 0,
                        facts=facts,
                    )
                    if type(status) is int:
                        failure.status_code = status
                        failure.http_status = status
                        failure.rate_limited = status == 429
                    failure.usage_metadata = getattr(exc, "usage_metadata", None)
                    failure.response_model = getattr(exc, "response_model", None)
                    raise failure from exc
                cause = cause.__cause__ or getattr(cause, "cause", None) or cause.__context__
            raise
