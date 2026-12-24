# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Agent-core model configuration and error adaptation without network calls."""

import pytest


def test_release_client_configuration_and_messages_are_adapted_without_network(monkeypatch):
    import asyncio

    llm = pytest.importorskip("openjiuwen.core.foundation.llm")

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
    from corsi.substrate.metering.model_client import AgentCoreClient, _OpenAICompatFallbackModel

    class Model(_OpenAICompatFallbackModel):
        def __init__(self):
            pass

        async def invoke(self, **kwargs):
            raise RuntimeError("wrapped provider error") from TimeoutError("transport timeout")

    client = object.__new__(AgentCoreClient)
    client.model = Model()
    with pytest.raises(AdapterError) as error:
        asyncio.run(client.invoke(messages=[]))
    assert error.value.retryable


def test_agent_core_client_and_runtime_logging_work_without_openjiuwen(tmp_path, monkeypatch):
    import asyncio
    import json
    import sys
    from types import SimpleNamespace

    from corsi.substrate.metering.model_client import AgentCoreClient, _OpenAICompatFallbackModel
    from corsi.substrate.telemetry.runtime_logging import emit, run_log_scope

    monkeypatch.setitem(sys.modules, "openjiuwen", None)
    monkeypatch.setitem(sys.modules, "openjiuwen.core.foundation.llm", None)
    monkeypatch.setitem(sys.modules, "openjiuwen.core.common.logging.default.default_impl", None)
    monkeypatch.setenv("CORSI_TEST_MODEL_KEY", "offline-fallback-key")

    client = AgentCoreClient(
        model="fallback-model",
        client_provider="OpenAI",
        api_base="https://example.invalid/v1",
        api_key_env="CORSI_TEST_MODEL_KEY",
        timeout=5,
        max_tokens=64,
    )
    assert isinstance(client.model, _OpenAICompatFallbackModel)

    async def fake_create(**_kwargs):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="fallback-ok"))], usage=None)

    client.model._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)))
    reply = asyncio.run(client.invoke(messages=[{"role": "user", "content": "hi"}]))
    assert reply.content == "fallback-ok"

    with run_log_scope(tmp_path, "fallback-run"):
        emit("fallback_event", ok=True)
    log_path = tmp_path / "logs/runtime.log"
    events = [json.loads(line)["event"] for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert events == ["run_entered", "fallback_event", "run_left"]
