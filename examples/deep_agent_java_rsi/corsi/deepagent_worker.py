# coding: utf-8
"""CO-RSI Worker 模型客户端：从环境变量读取 OpenAI 兼容服务。

演进阶段的 Diagnose / Optimize 算子通过 ``ctx.model.invoke(messages=...)`` 调用本类。
底层复用框架内置 ``AgentCoreClient``，这里只负责把环境变量名解析为连接参数，
密钥本身从不写入 Recipe 或日志。
"""

import os

from corsi.contracts.benchmark import AdapterError
from corsi.substrate.configuration import fields, integer, number, text
from corsi.substrate.metering.model_client import AgentCoreClient


class ChatClient:
    """复用内置 AgentCoreClient 的环境变量配置包装。"""

    metering = "external"
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(
            config,
            {
                "base_url_env": "OPENAI_BASE_URL",
                "api_key_env": "OPENAI_API_KEY",
                "model_env": "MODEL_NAME",
                "client_provider": "OpenAI",
                "timeout": 180,
                "max_tokens": 8192,
                "temperature": None,
            },
        )
        for key in ("base_url_env", "api_key_env", "model_env"):
            text(result[key], key)
            if not result[key].isidentifier():
                raise ValueError(f"{key} must be an environment variable name")
        text(result["client_provider"], "client_provider")
        number(result["timeout"], "timeout")
        integer(result["max_tokens"], "max_tokens", 1)
        if result["temperature"] is not None:
            number(result["temperature"], "temperature", inclusive=True)
        return result

    def __init__(
        self,
        base_url_env="OPENAI_BASE_URL",
        api_key_env="OPENAI_API_KEY",
        model_env="MODEL_NAME",
        client_provider="OpenAI",
        timeout=180,
        max_tokens=8192,
        temperature=None,
    ):
        _env_value(api_key_env, strip=False)
        self._client = AgentCoreClient(
            model=_env_value(model_env),
            client_provider=client_provider,
            api_base=_env_value(base_url_env).rstrip("/"),
            api_key_env=api_key_env,
            timeout=timeout,
            max_tokens=max_tokens,
            temperature=temperature,
        )

    async def invoke(self, *, messages, **kwargs):
        return await self._client.invoke(messages=messages, **kwargs)


def _env_value(name, *, strip=True):
    value = os.environ.get(name)
    if value is None or not value.strip():
        raise AdapterError(f"缺少环境变量 {name}", fatal=True)
    return value.strip() if strip else value
