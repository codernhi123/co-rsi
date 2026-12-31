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


def test_release_client_supports_agent_messages_passthrough_and_uncapped_max_tokens(monkeypatch):
    import asyncio

    llm = pytest.importorskip("openjiuwen.core.foundation.llm")

    from corsi.substrate.configuration import ConfigurationError
    from corsi.substrate.metering.model_client import AgentCoreClient

    captured = {}

    class Model:
        def __init__(self, client, request):
            captured.update(client=client, request=request)

        async def invoke(self, **kwargs):
            captured["invoke"] = kwargs
            return "invoke-ok"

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
    assert legacy_normalized["max_tokens"] == 4096

    with pytest.raises(ConfigurationError, match="max_tokens"):
        AgentCoreClient.normalize_config(
            dict(
                model="m",
                client_provider="OpenAI",
                api_base="https://example.invalid/v1",
                api_key_env="CORSI_TEST_MODEL_KEY",
                max_tokens=0,
            ),
            base_dir=None,
        )

    normalized = AgentCoreClient.normalize_config(
        dict(
            model="m",
            client_provider="OpenAI",
            api_base="https://example.invalid/v1",
            api_key_env="CORSI_TEST_MODEL_KEY",
            max_tokens=None,
            reasoning=dict(effort="medium"),
            context_window=200000,
        ),
        base_dir=None,
    )
    assert normalized["max_tokens"] is None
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
    assert captured["request"].max_tokens is None
    assert captured["request"].reasoning is not None
    assert captured["request"].reasoning.effort == "medium"
    assert captured["request"].context_window == 200000


def test_release_client_resolves_model_env_and_api_base_env_at_runtime(monkeypatch):
    import asyncio

    llm = pytest.importorskip("openjiuwen.core.foundation.llm")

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
            api_base_env="CORSI_TEST_BASE",
            model_env="CORSI_TEST_MODEL",
            timeout=45,
            max_tokens=2048,
        ),
        base_dir=None,
    )
    assert "model" not in normalized and "api_base" not in normalized
    assert normalized["model_env"] == "CORSI_TEST_MODEL"
    assert normalized["api_base_env"] == "CORSI_TEST_BASE"

    with pytest.raises(ConfigurationError, match="model"):
        AgentCoreClient.normalize_config(
            dict(
                client_provider="OpenAI",
                api_key_env="CORSI_TEST_KEY",
                api_base_env="CORSI_TEST_BASE",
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


def test_adapt_messages_none_content_and_tool_calls_json_encoding():
    import json

    from corsi.substrate.metering.model_client import _adapt_messages, _adapt_tool_calls

    msgs = _adapt_messages(
        [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": "1", "name": "f", "arguments": {"x": 1, "ok": True}}],
            },
            {"role": "tool", "tool_call_id": "1", "content": None},
        ]
    )
    assert msgs[0].content == ""
    assert msgs[1].content == ""
    calls = _adapt_tool_calls(
        [
            {"id": "1", "name": "f", "arguments": {"x": 1, "ok": True}},
            {"id": "2", "name": "g", "arguments": {}},
            {"id": "3", "name": "h", "arguments": None},
        ]
    )
    assert json.loads(calls[0].arguments) == {"x": 1, "ok": True}
    assert calls[1].arguments == "{}"
    assert calls[2].arguments == ""


def test_openai_compat_fallback_preserves_tool_calls_and_reasoning():
    import asyncio
    from types import SimpleNamespace

    from corsi.substrate.metering.model_client import _OpenAICompatFallbackModel

    fake_tc = [SimpleNamespace(id="tc1", function=SimpleNamespace(name="search", arguments='{"q":"x"}'))]

    class _FakeCompletions:
        async def create(self, **kwargs):
            del kwargs
            return SimpleNamespace(
                model="gpt-4o",
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content="", tool_calls=fake_tc, reasoning_content="thinking...")
                    )
                ],
            )

    fallback = _OpenAICompatFallbackModel(
        model="gpt-4o",
        api_base="https://api.example.com/v1",
        api_key="k",
        timeout=10,
        max_tokens=None,
        temperature=None,
    )
    fallback._client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))
    res = asyncio.run(fallback.invoke(messages=[{"role": "user", "content": "hi"}]))
    assert res.tool_calls == fake_tc
    assert res.reasoning_content == "thinking..."


def test_openai_compat_fallback_respects_per_call_max_tokens_and_assistant_tool_calls_without_content():
    import asyncio
    from types import SimpleNamespace

    from corsi.substrate.metering.model_client import AgentCoreClient, _OpenAICompatFallbackModel

    seen_reqs: list[dict] = []

    class _RecordingCompletions:
        async def create(self, **kwargs):
            seen_reqs.append(dict(kwargs))
            return SimpleNamespace(
                model="gpt-4o",
                usage=SimpleNamespace(prompt_tokens=4, completion_tokens=2),
                choices=[SimpleNamespace(message=SimpleNamespace(content="ok", tool_calls=[]))],
            )

    fallback = _OpenAICompatFallbackModel(
        model="gpt-4o",
        api_base="https://api.example.com/v1",
        api_key="k",
        timeout=10,
        max_tokens=4096,
        temperature=None,
    )
    fallback._client = SimpleNamespace(chat=SimpleNamespace(completions=_RecordingCompletions()))

    # Per-call max_tokens overrides configured default 4096; omitted uses default 4096.
    asyncio.run(fallback.invoke(messages=[{"role": "user", "content": "hi"}], max_tokens=128))
    asyncio.run(fallback.invoke(messages=[{"role": "user", "content": "hi"}]))
    assert seen_reqs[0]["max_tokens"] == 128
    assert seen_reqs[1]["max_tokens"] == 4096

    # AgentCoreClient fallback path allows assistant tool_calls messages without "content" (while rejecting bare user).
    client = object.__new__(AgentCoreClient)
    client.model = fallback
    asyncio.run(
        client.invoke(
            messages=[
                {"role": "user", "content": "run tool"},
                {"role": "assistant", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "f"}}]},
                {"role": "tool", "tool_call_id": "c1", "content": "res"},
            ]
        )
    )
    assert seen_reqs[2]["messages"][1]["content"] == ""
    with pytest.raises(KeyError, match="content"):
        asyncio.run(client.invoke(messages=[{"role": "user"}]))
