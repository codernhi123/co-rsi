# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Agent-core model configuration and error adaptation without network calls."""

import pytest


def test_release_client_configuration_and_messages_are_adapted_without_network(monkeypatch):
    import asyncio

    import openjiuwen.core.foundation.llm as llm

    from corsi.substrate.metering.model_client import AgentCoreClient

    captured = {}

    class Model:
        def __init__(self, client, request):
            captured.update(client=client, request=request)

        async def invoke(self, **kwargs):
            captured.update(kwargs)
            return "response"

    monkeypatch.setattr(llm, "Model", Model)
    monkeypatch.setenv("CORSI_TEST_MODEL_KEY", "offline-test-value")
    client = AgentCoreClient(
        model="configured-model",
        client_provider="OpenAI",
        api_base="https://example.invalid/v1",
        api_key_env="CORSI_TEST_MODEL_KEY",
        timeout=12,
        max_tokens=150,
    )
    assert (
        asyncio.run(
            client.invoke(
                messages=[
                    dict(role="system", content="instruction"),
                    dict(role="user", content="data"),
                    dict(role="assistant", content="draft"),
                    dict(role="user", content="refine"),
                ]
            )
        )
        == "response"
    )
    assert captured["client"].max_retries == 0 and captured["client"].timeout == 12
    assert captured["request"].model_name == "configured-model" and captured["request"].max_tokens == 150
    assert isinstance(captured["messages"][0], llm.SystemMessage)
    assert isinstance(captured["messages"][1], llm.UserMessage)
    assert isinstance(captured["messages"][2], llm.AssistantMessage)
    assert isinstance(captured["messages"][3], llm.UserMessage)
    assert [m.content for m in captured["messages"]] == ["instruction", "data", "draft", "refine"]
    with pytest.raises(KeyError, match="unsupported"):
        asyncio.run(client.invoke(messages=[dict(role="unsupported", content="x")]))


def test_release_client_transient_error_uses_stage_recovery():
    import asyncio

    from corsi.contracts.benchmark import AdapterError
    from corsi.substrate.metering.model_client import AgentCoreClient

    class Model:
        async def invoke(self, **kwargs):
            raise RuntimeError("wrapped provider error") from TimeoutError("transport timeout")

    client = object.__new__(AgentCoreClient)
    client.model = Model()
    with pytest.raises(AdapterError) as error:
        asyncio.run(client.invoke(messages=[]))
    assert error.value.retryable


def test_release_client_supports_agent_messages_passthrough_and_streaming(monkeypatch):
    import asyncio

    import openjiuwen.core.foundation.llm as llm

    from corsi.substrate.metering.model_client import AgentCoreClient

    captured = {}

    class Model:
        def __init__(self, client, request):
            captured.update(client=client, request=request)

        async def invoke(self, **kwargs):
            captured["invoke"] = kwargs
            return "invoke-ok"

        async def stream(self, **kwargs):
            captured["stream"] = kwargs
            for chunk in ("c1", "c2"):
                yield chunk

    monkeypatch.setattr(llm, "Model", Model)
    monkeypatch.setenv("CORSI_TEST_MODEL_KEY", "offline-test-value")
    legacy_normalized = AgentCoreClient.normalize_config(
        dict(
            model="m",
            client_provider="OpenAI",
            api_base="https://example.invalid/v1",
            api_key_env="CORSI_TEST_MODEL_KEY",
        ),
        base_dir=None,
    )
    assert set(legacy_normalized) == {
        "model",
        "client_provider",
        "api_base",
        "api_key_env",
        "timeout",
        "max_tokens",
        "temperature",
    }
    from corsi.substrate.configuration import ConfigurationError

    with pytest.raises(ConfigurationError, match="max_tokens"):
        AgentCoreClient.normalize_config(
            dict(
                model="m",
                client_provider="OpenAI",
                api_base="https://example.invalid/v1",
                api_key_env="CORSI_TEST_MODEL_KEY",
                max_tokens=None,
            ),
            base_dir=None,
        )
    normalized = AgentCoreClient.normalize_config(
        dict(
            model="m",
            client_provider="OpenAI",
            api_base="https://example.invalid/v1",
            api_key_env="CORSI_TEST_MODEL_KEY",
            max_tokens=4096,
            reasoning=dict(effort="medium"),
            context_window=200000,
        ),
        base_dir=None,
    )
    client = AgentCoreClient(**normalized)
    raw_user = llm.UserMessage(content="already-typed")
    messages = [
        dict(role="system", content="sys"),
        raw_user,
        dict(
            role="assistant",
            content="",
            reasoning_content="thinking",
            tool_calls=[dict(id="tc1", name="write_draft", arguments='{"text": "hi"}')],
        ),
        dict(role="tool", content="drafted d1", tool_call_id="tc1"),
    ]
    assert asyncio.run(client.invoke(messages=messages, tools=[{"name": "write_draft"}])) == "invoke-ok"
    sent = captured["invoke"].get("messages")
    assert isinstance(sent[0], llm.SystemMessage)
    assert sent[1] is raw_user
    assert isinstance(sent[2], llm.AssistantMessage)
    assert sent[2].reasoning_content == "thinking"
    assert sent[2].tool_calls[0].name == "write_draft"
    assert isinstance(sent[3], llm.ToolMessage) and sent[3].tool_call_id == "tc1"
    assert captured["invoke"].get("tools") == [{"name": "write_draft"}]

    async def collect():
        return [chunk async for chunk in client.stream(messages=messages)]

    assert asyncio.run(collect()) == ["c1", "c2"]
    assert captured["request"].max_tokens == 4096
    assert captured["request"].context_window == 200000


def test_release_client_stream_transient_error():
    import asyncio

    from corsi.contracts.benchmark import AdapterError
    from corsi.substrate.metering.model_client import AgentCoreClient

    class Model:
        async def stream(self, **kwargs):
            raise ConnectionError("reset by peer")
            yield "never"

    client = object.__new__(AgentCoreClient)
    client.model = Model()

    async def collect():
        return [chunk async for chunk in client.stream(messages=[])]

    with pytest.raises(AdapterError) as error:
        asyncio.run(collect())
    assert error.value.retryable


def test_release_client_resolves_model_env_and_base_url_env_at_runtime(monkeypatch):
    import asyncio

    import openjiuwen.core.foundation.llm as llm

    from corsi.substrate.configuration import ConfigurationError
    from corsi.substrate.metering.model_client import AgentCoreClient

    captured = {}

    class Model:
        def __init__(self, client, request):
            captured.update(client=client, request=request)

        async def invoke(self, **kwargs):
            captured["invoke"] = kwargs
            return "tool-ok"

    monkeypatch.setattr(llm, "Model", Model)
    normalized = AgentCoreClient.normalize_config(
        dict(
            client_provider="OpenAI",
            api_key_env="CORSI_TEST_KEY",
            base_url_env="CORSI_TEST_BASE",
            model_env="CORSI_TEST_MODEL",
            timeout=45,
            max_tokens=2048,
        ),
        base_dir=None,
    )
    assert "model" not in normalized and "api_base" not in normalized
    assert normalized["model_env"] == "CORSI_TEST_MODEL"
    assert normalized["base_url_env"] == "CORSI_TEST_BASE"

    with pytest.raises(ConfigurationError, match="model"):
        AgentCoreClient.normalize_config(
            dict(
                client_provider="OpenAI",
                api_key_env="CORSI_TEST_KEY",
                base_url_env="CORSI_TEST_BASE",
                model="explicit",
                model_env="CORSI_TEST_MODEL",
            ),
            base_dir=None,
        )

    monkeypatch.setenv("CORSI_TEST_KEY", "secret-val")
    monkeypatch.setenv("CORSI_TEST_BASE", "https://example.invalid/v1")
    monkeypatch.setenv("CORSI_TEST_MODEL", "runtime-model-v1")
    client = AgentCoreClient(**normalized)
    assert client.model_name == "runtime-model-v1"
    assert captured["client"].api_base == "https://example.invalid/v1"
    assert captured["request"].model_name == "runtime-model-v1"
    assert asyncio.run(client.invoke(messages=[dict(role="user", content="hi")], tools=[{"name": "t"}])) == "tool-ok"
    assert captured["invoke"]["tools"] == [{"name": "t"}]
