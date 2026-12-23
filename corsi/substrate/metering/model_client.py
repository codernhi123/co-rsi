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


class AgentCoreClient:
    metering = "external"
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        from urllib.parse import urlsplit

        from corsi.substrate.configuration import ConfigurationError, fields, integer, number, text

        result = fields(
            config,
            {"timeout": 30, "max_tokens": 4096, "temperature": None},
            ("model", "client_provider", "api_base", "api_key_env"),
        )
        for key in ("model", "client_provider", "api_base", "api_key_env"):
            text(result[key], key)
        if not result["api_key_env"].isidentifier():
            raise ConfigurationError("api_key_env", "Expected an environment variable name")
        url = urlsplit(result["api_base"])
        url_error = "Expected an HTTP service URL without credentials"
        if url.scheme not in ("http", "https") or not url.hostname:
            raise ConfigurationError("api_base", url_error)
        if url.username or url.password:
            raise ConfigurationError("api_base", url_error)
        if url.query or url.fragment:
            raise ConfigurationError("api_base", url_error)
        number(result["timeout"], "timeout")
        integer(result["max_tokens"], "max_tokens", 1)
        if result["temperature"] is not None:
            number(result["temperature"], "temperature", inclusive=True)
        return result

    def __init__(
        self,
        *,
        model,
        client_provider,
        api_base,
        api_key_env,
        timeout=30,
        max_tokens=4096,
        temperature=None,
    ):
        from openjiuwen.core.foundation.llm import Model, ModelClientConfig, ModelRequestConfig

        self.model = Model(
            ModelClientConfig(
                client_provider=client_provider,
                api_base=api_base,
                api_key=os.environ[api_key_env],
                timeout=timeout,
                max_retries=0,
                # Synchronous operators can run each request in a new event loop.
                use_shared_llm_http_client=False,
            ),
            ModelRequestConfig(model=model, max_tokens=max_tokens, temperature=temperature),
        )

    async def invoke(self, *, messages, **kwargs):
        from openjiuwen.core.foundation.llm import AssistantMessage, SystemMessage, UserMessage

        classes = {"system": SystemMessage, "user": UserMessage, "assistant": AssistantMessage}
        try:
            typed_messages = []
            for message in messages:
                role = message.get("role")
                message_class = classes.get(role)
                if message_class is None:
                    raise KeyError(role)
                if "content" not in message:
                    raise KeyError("content")
                typed_messages.append(message_class(content=message.get("content")))
            return await self.model.invoke(messages=typed_messages, **kwargs)
        except Exception as exc:
            from corsi.contracts.benchmark import AdapterError

            cause, seen = exc, set()
            while cause is not None and id(cause) not in seen:
                seen.add(id(cause))
                status = getattr(cause, "status_code", None)
                transient = isinstance(cause, (TimeoutError, ConnectionError)) or (
                    type(status) is int and (status in (408, 429) or 500 <= status < 600)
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
