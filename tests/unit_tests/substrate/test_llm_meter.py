# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""S_06 normalization, replay, budgets and release callback integration."""

import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest

from corsi.substrate.metering.llm_meter import (
    BudgetExhausted,
    CallContext,
    MeterPersistenceError,
    UsageMeter,
    UsageRecorder,
    normalize_usage,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def runtime_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    import yaml

    config = dict(
        unit="per_million_tokens",
        providers={
            "anthropic": {
                "models": {
                    "claude-haiku-4-5-20251001": dict(
                        currency="USD",
                        pricing=dict(
                            mode="fixed",
                            rates=dict(input="1", cache_read="0.10", cache_write="1.25", output="5"),
                        ),
                    )
                }
            }
        },
    )
    path = tmp_path / "prices.yaml"
    path.write_text(yaml.safe_dump(config))
    monkeypatch.setenv("CORSI_PRICES_FILE", str(path))
    (tmp_path / "empty.yaml").write_text(yaml.safe_dump(dict(unit="per_million_tokens", providers={})))


CTX = CallContext("run", "worker_usage", "diagnose")


def record(meter, identity="call", usage=None, **kwargs):
    return meter.record(
        identity,
        CTX,
        usage
        if usage is not None
        else dict(input_tokens=100, output_tokens=20, cache_read_tokens=0, cache_write_tokens=0),
        provider="anthropic",
        model="claude-haiku-4-5-20251001",
        **kwargs,
    )


def test_cache_and_reasoning_not_double_counted():
    raw = dict(
        input_tokens=600,
        cache_read_tokens=300,
        cache_write_tokens=100,
        output_tokens=200,
        reasoning_tokens=50,
    )
    exclusive = normalize_usage(raw, input_includes_cache=False)
    inclusive = normalize_usage(dict(raw, input_tokens=1000))
    assert exclusive["known_tokens"] == inclusive["known_tokens"] == 1200
    assert exclusive["ordinary_input"] == inclusive["ordinary_input"] == 600


@pytest.mark.parametrize("value", [-1, True, "3", 1.2])
def test_bad_counts_remain_unknown(value):
    usage = normalize_usage(dict(input_tokens=value, output_tokens=20))
    assert usage["input_tokens"] is None and usage["known_tokens"] == 20
    assert not usage["complete"] and usage["diagnostics"]


def test_missing_external_and_automatic_usage_are_counted():
    facts = []
    meter = UsageMeter("run", facts.append)
    assert not meter.record("external", CTX, None, provider="x", model="y")["usage"]["complete"]
    assert len(facts) == 1
    meter.record("automatic", CTX, None, provider="x", model="y", automatic=True)
    assert meter.summary()["incomplete_usage"] == 2
    assert meter.summary()["known_calls"] == 2


def test_exact_dedupe_and_actual_retries():
    facts = []
    meter = UsageMeter("run", facts.append)
    record(meter)
    record(meter)
    record(meter, "retry")
    assert len(facts) == 2 and meter.summary()["known_tokens"] == 240
    with pytest.raises(ValueError):
        record(meter, usage={"input_tokens": 500})


@pytest.mark.parametrize("reverse", [False, True])
def test_detail_supersedes_aggregate_in_either_order(reverse):
    meter = UsageMeter("run", lambda _: None)
    operations = [("detail", {}), ("aggregate", dict(granularity="aggregate", call_count=None))]
    for identity, options in reversed(operations) if reverse else operations:
        record(meter, identity, scope_id="target-execution", **options)
    assert meter.summary()["known_tokens"] == 120
    assert meter.summary()["known_calls"] == 1


def test_cost_and_budget_do_not_add_provider_charge():
    meter = UsageMeter("run", lambda _: None, token_limit=120)
    fact = record(meter, provider_cost=dict(amount="99", currency="USD"))
    assert fact["estimate"]["amount"] == "0.0002"
    assert meter.summary()["known_cost"] == "0.0002"
    with pytest.raises(BudgetExhausted):
        meter.check_budget()
    record(meter, "already-in-flight")
    assert meter.summary()["known_tokens"] == 240


def test_concurrent_accounting_and_run_separation():
    meter = UsageMeter("run", lambda _: None)
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda i: record(meter, str(i)), range(100)))
    assert meter.summary()["known_tokens"] == 12000
    other = UsageMeter("other", lambda _: None)
    with pytest.raises(ValueError):
        record(other)
    assert other.summary()["known_tokens"] == 0


def test_save_failure_pauses_and_replays_without_new_request():
    facts = []

    def save(fact):
        if not facts:
            facts.append(fact)
            raise OSError("disk")
        assert fact == facts[0]

    meter = UsageMeter("run", save)
    with pytest.raises(MeterPersistenceError):
        record(meter)
    with pytest.raises(MeterPersistenceError):
        meter.check_budget()
    meter.retry_pending()
    assert meter.summary()["known_tokens"] == 120


def test_durable_rebuild_keeps_original_price(tmp_path):
    from corsi.substrate.storage.archive import Archive

    archive = Archive(tmp_path, "run", snapshots={})
    meter = UsageMeter("run", UsageRecorder(archive))
    record(meter)
    restored = UsageMeter("run", lambda _: None, price_file="empty.yaml")
    restored.restore(UsageRecorder(archive).facts())
    assert len(archive.query(kind="usage_recorded")) == 1
    assert archive.operator_history() == []
    assert restored.summary() == meter.summary()


def test_agent_core_model_call_scope_and_default_usage_fields():
    pytest.importorskip("openjiuwen")
    from openjiuwen.core.foundation.llm import Model, ModelClientConfig, ModelRequestConfig
    from openjiuwen.core.foundation.llm.schema.message import AssistantMessage, UsageMetadata

    from corsi.substrate.metering.agent_core_meter import MeteredModel

    facts = []
    meter = UsageMeter("run", facts.append)
    model = Model(
        ModelClientConfig(client_provider="OpenAI", api_key="test-only", api_base="http://127.0.0.1:1"),
        ModelRequestConfig(model="test"),
    )

    # Replace the network client before rebuilding its event wrappers below.
    async def response(**kwargs):
        return AssistantMessage(
            content="",
            usage_metadata=UsageMetadata(output_tokens=20),
            response_model="actual-model",
        )

    from openjiuwen.core.runner import Runner
    from openjiuwen.core.runner.callback.events import LLMCallEvents

    model._client.invoke = Runner.callback_framework.emit_after(LLMCallEvents.LLM_INVOKE_OUTPUT)(response)
    wrapped = MeteredModel(model, meter, provider="openai", model_name="configured")
    result = asyncio.run(wrapped.invoke(CTX, messages=[]))
    assert result.content == ""
    assert facts[0]["model"] == "actual-model"
    assert facts[0]["usage"]["input_tokens"] is None
    assert facts[0]["usage"]["known_tokens"] == 20
    assert len(facts[0]["call_id"]) == 32


@pytest.mark.parametrize("interrupt", [False, True])
def test_stream_cumulative_usage_and_interruption(interrupt):
    pytest.importorskip("openjiuwen")
    from openjiuwen.core.foundation.llm.call_scope import LlmCallScope
    from openjiuwen.core.foundation.llm.schema.message import AssistantMessage, UsageMetadata
    from openjiuwen.core.runner import Runner
    from openjiuwen.core.runner.callback.events import LLMCallEvents

    from corsi.substrate.metering.agent_core_meter import MeteredModel

    class StreamModel:
        async def stream(self, **kwargs):
            with LlmCallScope():
                for count in (10, 10, 20):
                    result = AssistantMessage(
                        content="x",
                        usage_metadata=UsageMetadata(input_tokens=100, output_tokens=count),
                    )
                    await Runner.callback_framework.trigger(LLMCallEvents.LLM_STREAM_OUTPUT, result=result)
                    yield result
                if kwargs.get("interrupt"):
                    raise ConnectionError("stream disconnected")

    facts = []
    wrapped = MeteredModel(StreamModel(), UsageMeter("run", facts.append), provider="test", model_name="test")

    async def consume():
        return [chunk async for chunk in wrapped.stream(CTX, interrupt=interrupt)]

    if interrupt:
        with pytest.raises(ConnectionError):
            asyncio.run(consume())
    else:
        assert len(asyncio.run(consume())) == 3
    assert len(facts) == 1 and facts[0]["usage"]["known_tokens"] == 120
    assert facts[0]["usage"]["complete"] is not interrupt


def test_parallel_model_contexts_and_failed_persistence_keep_result():
    pytest.importorskip("openjiuwen")
    from openjiuwen.core.foundation.llm.call_scope import LlmCallScope
    from openjiuwen.core.foundation.llm.schema.message import AssistantMessage, UsageMetadata
    from openjiuwen.core.runner import Runner
    from openjiuwen.core.runner.callback.events import LLMCallEvents

    from corsi.substrate.metering.agent_core_meter import MeteredModel, ModelResultPersistenceError

    class Model:
        async def invoke(self, **kwargs):
            with LlmCallScope():
                await asyncio.sleep(0)
                response = AssistantMessage(
                    content="kept", usage_metadata=UsageMetadata(input_tokens=10, output_tokens=20)
                )
                await Runner.callback_framework.trigger(LLMCallEvents.LLM_INVOKE_OUTPUT, result=response)
                return response

    facts = []
    meter = UsageMeter("run", facts.append)
    wrapped = MeteredModel(Model(), meter, provider="test", model_name="model")
    contexts = [CallContext("run", purpose, "test") for purpose in ("worker_usage", "target_usage", "grading_usage")]

    async def concurrent():
        await asyncio.gather(*(wrapped.invoke(ctx) for ctx in contexts))

    asyncio.run(concurrent())
    assert len({fact["call_id"] for fact in facts}) == 3
    for ctx in contexts:
        assert meter.summary(purpose=ctx.purpose)["known_tokens"] == 30

    def fail(_):
        raise OSError("disk")

    broken = MeteredModel(Model(), UsageMeter("run", fail), provider="test", model_name="model")
    with pytest.raises(ModelResultPersistenceError) as exc:
        asyncio.run(broken.invoke(CTX))
    assert exc.value.result.content == "kept"


def test_external_target_budget_stops_before_next_stage():
    from tests.support.evaluation import run, setup

    evaluator, target, _, _ = setup()
    meter = UsageMeter("run", lambda _: None, token_limit=1)
    evaluator.usage_meter = meter
    original = target.execute

    def execute(*args, **kwargs):
        result = original(*args, **kwargs)
        result["token_usage"] = dict(provider="test", model="test", usage=dict(input_tokens=100, output_tokens=10))
        return result

    target.execute = execute
    report = run(evaluator)
    assert target.calls == ["0"]
    assert report["items"][0]["reason"] == "budget_exhausted"
    assert report["not_started"] == 9
    assert meter.summary()["known_tokens"] == 110


def test_release_anthropic_usage_mapping():
    from types import SimpleNamespace

    pytest.importorskip("openjiuwen")
    from openjiuwen.core.foundation.llm.model_clients.anthropic_model_client import (
        AnthropicModelClient,
    )

    client = object.__new__(AnthropicModelClient)
    client.model_config = SimpleNamespace(model_name="claude-haiku-4-5-20251001")
    raw = SimpleNamespace(
        input_tokens=600,
        cache_read_input_tokens=300,
        cache_creation_input_tokens=100,
        output_tokens=200,
    )
    mapped = client._usage_from_anthropic(raw)
    usage = normalize_usage(mapped.model_dump(exclude_unset=True))
    assert usage["input_tokens"] == 1000 and usage["known_tokens"] == 1200
    assert usage["ordinary_input"] == 600


def test_unknown_price_partial_cost_and_currency_selection():
    meter = UsageMeter("run", lambda _: None, cost_limit="0.0001")
    record(meter, usage=dict(input_tokens=100, output_tokens=20))
    summary = meter.summary()
    assert summary["incomplete_cost"] == 1
    assert summary["known_cost"] == "0.0001"
    assert summary["complete_cost"] == "0"
    meter.check_budget()
    unknown = UsageMeter("run", lambda _: None, price_file="empty.yaml")
    record(unknown)
    assert unknown.summary()["incomplete_cost"] == 1
    assert unknown.summary()["known_tokens"] == 120
    provider = UsageMeter("run", lambda _: None, cost_basis="provider", currency="CNY")
    record(provider, provider_cost=dict(amount="1.23", currency="CNY"))
    assert provider.summary()["known_cost"] == "1.23"


def test_negative_provider_cost_is_unknown_not_a_credit():
    meter = UsageMeter("run", lambda _: None, cost_basis="provider")
    record(meter, provider_cost=dict(amount="-1", currency="USD"))
    assert meter.summary()["known_cost"] == "0"
    assert meter.summary()["incomplete_cost"] == 1


def test_all_inflight_usage_survives_persistence_failure():
    facts = []

    def fail(_):
        raise OSError("disk unavailable")

    meter = UsageMeter("run", fail)
    for identity in ("first", "second"):  # test-lint: allow-loop (queues multiple pending records before retry)
        with pytest.raises(MeterPersistenceError):
            record(meter, identity)
    meter.save = facts.append
    meter.retry_pending()
    assert len(facts) == 2 and meter.summary()["known_tokens"] == 240


def test_delta_stream_usage():
    pytest.importorskip("openjiuwen")
    from openjiuwen.core.foundation.llm.schema.message import AssistantMessage, UsageMetadata

    from corsi.substrate.metering.agent_core_meter import MeteredModel

    class DeltaModel:
        async def stream(self, **kwargs):
            yield AssistantMessage(content="a", usage_metadata=UsageMetadata(input_tokens=10, output_tokens=2))
            yield AssistantMessage(content="b", usage_metadata=UsageMetadata(output_tokens=3))

    facts = []
    model = MeteredModel(
        DeltaModel(),
        UsageMeter("run", facts.append),
        provider="test",
        model_name="test",
        usage_mode="delta",
    )

    async def consume():
        return [chunk async for chunk in model.stream(CTX)]

    asyncio.run(consume())
    assert facts[0]["usage"]["known_tokens"] == 15


def test_real_model_stream_scope_is_stable():
    pytest.importorskip("openjiuwen")
    from openjiuwen.core.foundation.llm import Model, ModelClientConfig, ModelRequestConfig
    from openjiuwen.core.foundation.llm.call_scope import get_current_llm_call_id
    from openjiuwen.core.foundation.llm.schema.message import UsageMetadata
    from openjiuwen.core.foundation.llm.schema.message_chunk import AssistantMessageChunk
    from openjiuwen.core.runner import Runner
    from openjiuwen.core.runner.callback.events import LLMCallEvents

    from corsi.substrate.metering.agent_core_meter import MeteredModel

    model = Model(
        ModelClientConfig(client_provider="OpenAI", api_key="test-only", api_base="http://127.0.0.1:1"),
        ModelRequestConfig(model="test"),
    )
    ids = []

    async def chunks(**kwargs):
        for count in (10, 20):
            ids.append(get_current_llm_call_id())
            yield AssistantMessageChunk(
                content="x", usage_metadata=UsageMetadata(input_tokens=100, output_tokens=count)
            )

    model._client.stream = Runner.callback_framework.emit_after(LLMCallEvents.LLM_STREAM_OUTPUT, item_key="result")(
        chunks
    )
    facts = []
    wrapped = MeteredModel(model, UsageMeter("run", facts.append), provider="test", model_name="test")

    async def consume():
        return [chunk async for chunk in wrapped.stream(CTX, messages=[])]

    assert len(asyncio.run(consume())) == 2
    assert len(set(ids)) == 1 and ids[0] == facts[0]["call_id"]
    assert facts[0]["usage"]["known_tokens"] == 120


def test_bound_context_and_failed_call_usage():
    pytest.importorskip("openjiuwen")
    from openjiuwen.core.foundation.llm.schema.message import UsageMetadata

    from corsi.substrate.metering.agent_core_meter import BoundModel, MeteredModel

    class FailedCallError(Exception):
        usage_metadata = UsageMetadata(input_tokens=10, output_tokens=5)

    class Model:
        calls = 0

        async def invoke(self, **kwargs):
            self.calls += 1
            raise FailedCallError("provider failed after usage")

    facts = []
    model = Model()
    wrapped = MeteredModel(model, UsageMeter("run", facts.append), provider="test", model_name="test")
    with pytest.raises(ValueError):
        asyncio.run(wrapped.invoke(CallContext("other", "worker_usage", "diagnose")))
    assert model.calls == 0
    bound = BoundModel(wrapped, CTX)
    with pytest.raises(FailedCallError):
        asyncio.run(bound.invoke())
    assert facts[0]["usage"]["known_tokens"] == 15
    assert facts[0]["usage"]["complete"] is False


def test_archive_usage_write_is_idempotent_across_recorder_instances(tmp_path):
    from corsi.substrate.storage.archive import Archive

    archive = Archive(tmp_path, "run", snapshots={})
    recorder = UsageRecorder(archive)
    meter = UsageMeter("run", recorder)
    fact = record(meter)
    UsageRecorder(archive)(fact)
    assert len(archive.query(kind="usage_recorded")) == 1


def test_failed_external_target_usage_is_kept():
    from corsi.contracts.benchmark import AdapterError
    from tests.support.evaluation import run, setup

    evaluator, target, _, _ = setup()
    meter = UsageMeter("run", lambda _: None, token_limit=1)
    evaluator.usage_meter = meter

    def fail(*args, **kwargs):
        raise AdapterError(
            "temporary",
            retryable=True,
            facts=dict(token_usage=dict(provider="test", model="test", usage=dict(input_tokens=10, output_tokens=2))),
        )

    target.execute = fail
    report = run(evaluator)
    assert meter.summary()["known_tokens"] == 12
    assert report["items"][0]["reason"] == "budget_exhausted"


def test_complete_settled_cost_still_stops_when_other_usage_is_unknown():
    meter = UsageMeter("run", lambda _: None, cost_limit="0.0002")
    record(meter, "complete")
    meter.record("unknown", CTX, None, provider="unpriced", model="unknown")
    assert meter.summary()["complete_cost"] == "0.0002"
    with pytest.raises(BudgetExhausted):
        meter.check_budget()
