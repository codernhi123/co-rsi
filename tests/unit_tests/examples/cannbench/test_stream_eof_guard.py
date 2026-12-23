# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""An incomplete SSE stream must fail before a partial tool call is accepted."""

import asyncio
from types import SimpleNamespace

import pytest

from examples.cannbench.docker.patch_stream_eof import guard_stream_source

httpx = pytest.importorskip("httpx", reason="Jiuwen OpenAI receiver requires its HTTP backend environment")

SOURCE = """import httpx
class OpenAIModelClient:
    async def stream(self, chunks, branch='normal'):
        tracer_record_data = None
        try:
            final_message = None
            if branch == 'affinity':
                for parsed_chunk in chunks:
                    yield parsed_chunk
            elif branch == 'parser':
                for parsed_result in chunks:
                    yield parsed_result
            else:
                for parsed_chunk in chunks:
                    yield parsed_chunk
            if tracer_record_data:
                pass
        except Exception:
            raise
"""


async def consume(chunks, branch):
    namespace = {}
    exec(guard_stream_source(SOURCE), namespace)
    return [chunk async for chunk in namespace["OpenAIModelClient"]().stream(chunks, branch)]


@pytest.mark.parametrize("branch", ["normal", "parser", "affinity"])
def test_eof_without_terminal_choice_raises_instead_of_accepting_partial_output(branch):
    with pytest.raises(httpx.RemoteProtocolError, match="EOF before terminal"):
        asyncio.run(consume([SimpleNamespace(finish_reason=None, tool_calls='{"command":"partial')], branch))


@pytest.mark.parametrize("reason", ["stop", "tool_calls", "length", "content_filter"])
def test_explicit_terminal_is_preserved_and_usage_only_chunk_does_not_erase_it(reason):
    chunks = [
        SimpleNamespace(finish_reason=None),
        SimpleNamespace(finish_reason=reason),
        SimpleNamespace(finish_reason="null"),
    ]
    assert asyncio.run(consume(chunks, "normal")) == chunks


def test_empty_stream_is_not_a_successful_response():
    with pytest.raises(httpx.RemoteProtocolError):
        asyncio.run(consume([], "normal"))


def test_guard_is_idempotent_and_unknown_backend_layout_fails_closed():
    assert guard_stream_source(guard_stream_source(SOURCE)) == guard_stream_source(SOURCE)
    with pytest.raises(ValueError, match="layout"):
        guard_stream_source("class AnotherClient: pass\n")


AGENT_SOURCE = """class ReActAgent:
    async def _railed_model_call(self, ctx):
        session = ctx.session
        ai_message = ctx.response
        ctx.extra[MODEL_VISIBLE_OUTPUT_EMITTED_KEY] = False
        try:
            async for chunk in ctx.chunks():
                if chunk.reasoning_content:
                    ctx.extra[MODEL_VISIBLE_OUTPUT_EMITTED_KEY] = True
                    await session.write_stream(
                        OutputSchema(type='reasoning', payload=chunk.reasoning_content)
                    )
                if chunk.content:
                    ctx.extra[MODEL_VISIBLE_OUTPUT_EMITTED_KEY] = True
                    await session.write_stream(
                        OutputSchema(type='content', payload=chunk.content)
                    )
        except Exception as exc:
            raise
        self._raise_for_model_response_error(ai_message)
        if ai_message.usage_metadata:
            pass
        return ai_message
    def _raise_for_model_response_error(self, message):
        if message.error:
            raise ValueError('invalid response')
"""


@pytest.mark.parametrize("failure", ["eof", "invalid", None])
def test_failed_call_does_not_publish_text_or_disable_native_retry(failure):
    from examples.cannbench.docker.patch_stream_eof import guard_agent_source

    written = []

    async def write(output):
        written.append(output.payload)

    async def chunks():
        yield SimpleNamespace(reasoning_content="private partial", content="partial text")
        if failure == "eof":
            raise httpx.RemoteProtocolError("EOF before terminal")

    ns = {"MODEL_VISIBLE_OUTPUT_EMITTED_KEY": "visible", "OutputSchema": SimpleNamespace}
    exec(guard_agent_source(AGENT_SOURCE), ns)
    ctx = SimpleNamespace(
        session=SimpleNamespace(write_stream=write),
        extra={},
        chunks=chunks,
        response=SimpleNamespace(error=failure == "invalid", usage_metadata=None),
    )
    agent = ns["ReActAgent"]()
    if failure:
        with pytest.raises((httpx.RemoteProtocolError, ValueError)):
            asyncio.run(agent._railed_model_call(ctx))
        assert written == []
        assert ctx.extra["visible"] is False

        # Retry the same invocation with a complete response: discarded text is not replayed.
        async def complete():
            yield SimpleNamespace(reasoning_content="", content="complete text")

        ctx.chunks = complete
        ctx.response.error = False
        asyncio.run(agent._railed_model_call(ctx))
        assert written == ["complete text"]
    else:
        asyncio.run(agent._railed_model_call(ctx))
        assert written == ["private partial", "partial text"]
    assert ctx.extra["visible"] is True


def test_agent_delivery_patch_is_idempotent_and_rejects_unknown_layout():
    from examples.cannbench.docker.patch_stream_eof import guard_agent_source

    patched = guard_agent_source(AGENT_SOURCE)
    assert guard_agent_source(patched) == patched
    with pytest.raises(ValueError, match="layout"):
        guard_agent_source("class ReActAgent: pass")


RETRY_SOURCE = """class ModelAnomalyDetectionRail:
    def __init__(self):
        self.transient_retry_count = 0
    async def before_invoke(self, ctx):
        self.transient_retry_count = 0
    async def inspect_stream_chunk(self, ctx, chunk):
        pass
    def failure(self):
        if self.transient_retry_count >= 3:
            self.transient_retry_count = 0
            return False
        self.transient_retry_count += 1
        return True
"""


def test_success_restores_next_request_retry_budget_but_consecutive_failures_exhaust():
    from examples.cannbench.docker.patch_stream_eof import guard_retry_source

    ns = {"AgentCallbackContext": object}
    exec(guard_retry_source(RETRY_SOURCE), ns)
    rail = ns["ModelAnomalyDetectionRail"]()
    for _ in range(8):
        assert rail.failure() is True
        asyncio.run(rail.after_model_call(None))
        assert rail.transient_retry_count == 0
    assert [rail.failure() for _ in range(4)] == [True, True, True, False]


def test_retry_patch_rejects_existing_success_hook_and_is_idempotent():
    from examples.cannbench.docker.patch_stream_eof import guard_retry_source

    patched = guard_retry_source(RETRY_SOURCE)
    assert guard_retry_source(patched) == patched
    with pytest.raises(ValueError, match="hooks"):
        guard_retry_source(RETRY_SOURCE + "    async def after_model_call(self, ctx): pass\n")
