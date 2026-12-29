# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""agent-core release integration; no RSI state, workflows or Rails required."""

import contextlib
import time
import uuid
from contextvars import ContextVar

from corsi.substrate.metering.llm_meter import MeterPersistenceError

_active = ContextVar("corsi_model_call", default=None)
_STATE = {"installed": False}


def _observe_response(state, response):
    usage = getattr(response, "usage_metadata", None)
    if usage is not None:
        raw = usage.model_dump(exclude_unset=True)
        raw = {
            key: value
            for key, value in raw.items()
            if key.endswith("_tokens") or key in ("cache_authoritative", "cache_source")
        }
        # These clients synthesize zero for absent provider totals. Without raw
        # provider presence evidence a zero cannot be called a reported value.
        for key in ("input_tokens", "output_tokens"):
            if raw.get(key) == 0:
                raw[key] = None
        # agent-core clients expose cumulative usage for a request.
        for key, value in raw.items():
            if value is not None:
                if state["usage_mode"] == "delta" and type(value) is int and key.endswith("_tokens"):
                    state["usage"][key] = state["usage"].get(key, 0) + value
                else:
                    state["usage"][key] = value
    model = getattr(response, "response_model", None)
    if model:
        state["model"] = model


async def _observe(*args, **kwargs):
    state = _active.get()
    if state is None:
        return
    with contextlib.suppress(ImportError):
        from openjiuwen.core.foundation.llm.call_scope import get_current_llm_call_id

        call_id = get_current_llm_call_id()
        if call_id:
            state["call_id"] = call_id
    response = kwargs.get("result") or kwargs.get("response")
    if response is not None and state["usage_mode"] == "cumulative":
        _observe_response(state, response)


def _install():
    if _STATE["installed"]:
        return
    try:
        from openjiuwen.core.runner import Runner
        from openjiuwen.core.runner.callback.events import LLMCallEvents
    except ImportError:
        _STATE["installed"] = True
        return
    for event in (
        LLMCallEvents.LLM_INVOKE_INPUT,
        LLMCallEvents.LLM_INVOKE_OUTPUT,
        LLMCallEvents.LLM_STREAM_INPUT,
        LLMCallEvents.LLM_STREAM_OUTPUT,
        LLMCallEvents.LLM_OUTPUT,
        LLMCallEvents.LLM_CALL_ERROR,
    ):
        Runner.callback_framework.register_sync(event, _observe, namespace="corsi-meter")
    _STATE["installed"] = True


class ModelResultPersistenceError(MeterPersistenceError):
    def __init__(self, result, error):
        super().__init__("Model completed but usage persistence failed; retry meter persistence")
        self.result = result
        self.call_error = error


class MeteredModel:
    """Use one shared UsageMeter per run and explicit context per invocation.

    Normalization flags describe the selected client protocol. agent-core's
    Anthropic client already includes cache input and reasoning in output totals.
    Missing cache categories remain unknown unless the client contract proves zero.
    """

    def __init__(
        self,
        model,
        meter,
        *,
        provider,
        model_name,
        normalization=None,
        usage_mode="cumulative",
        metering="external",
        trace=None,
    ):
        if usage_mode not in ("cumulative", "delta"):
            raise ValueError("Unknown stream usage mode")
        self.trace = trace
        self.usage_mode = usage_mode
        self.metering = metering
        _install()
        self.model, self.meter = model, meter
        self.provider, self.model_name = provider, model_name
        self.normalization = normalization or {}

    def _start(self, context):
        if context.run_id != self.meter.run_id:
            raise ValueError("Model context belongs to another run")
        self.meter.check_budget()
        state = dict(call_id=uuid.uuid4().hex, model="", usage={}, usage_mode=self.usage_mode)
        from corsi.substrate.telemetry.runtime_logging import emit

        emit(
            "model_call_started",
            model_call_id=state["call_id"],
            scope_id=getattr(context, "scope_id", None),
        )
        return state

    def _finish(self, state, context, start, complete, result, error):
        from corsi.substrate.telemetry.runtime_logging import emit

        emit(
            "model_call_finished",
            model_call_id=state["call_id"],
            complete=complete,
            elapsed=time.monotonic() - start,
            scope_id=getattr(context, "scope_id", None),
        )
        try:
            self.meter.record(
                state["call_id"],
                context,
                state["usage"],
                provider=self.provider,
                model=state["model"],
                elapsed=time.monotonic() - start,
                complete=complete,
                normalization=self.normalization,
                automatic=True,
                metering=self.metering,
                scope_id=getattr(context, "scope_id", None),
            )
        except MeterPersistenceError as exc:
            raise ModelResultPersistenceError(result, error) from exc

    def _trace(self, state, name, value):
        if self.trace is not None:
            self.trace(state["call_id"], name, value)

    async def invoke(self, context, **kwargs):
        state = self._start(context)
        self._trace(state, "request", kwargs)
        token = _active.set(state)
        start, result, error = time.monotonic(), None, None
        try:
            result = await self.model.invoke(**kwargs)
            _observe_response(state, result)
            self._trace(state, "response", result)
            return result
        except BaseException as exc:
            error = exc
            usage = getattr(exc, "usage_metadata", None)
            if usage is not None:
                _observe_response(state, exc)
            raise
        finally:
            _active.reset(token)
            self._finish(state, context, start, error is None, result, error)

    async def stream(self, context, **kwargs):
        state = self._start(context)
        self._trace(state, "request", kwargs)
        token = _active.set(state)
        start, complete, error, last = time.monotonic(), False, None, None
        stream = self.model.stream(**kwargs)
        try:
            async for chunk in stream:
                last = chunk
                _observe_response(state, chunk)
                from corsi.substrate.telemetry.runtime_logging import emit

                emit("model_stream_chunk", model_call_id=state["call_id"])
                yield chunk
            complete = True
            self._trace(state, "response", last)
        except BaseException as exc:
            error = exc
            raise
        finally:
            try:
                await stream.aclose()
            finally:
                _active.reset(token)
                self._finish(state, context, start, complete, last, error)


class BoundModel:
    """A phase capability whose caller cannot replace the usage context."""

    def __init__(self, model: MeteredModel, context):
        self._model, self._context = model, context

    async def invoke(self, **kwargs):
        return await self._model.invoke(self._context, **kwargs)

    def stream(self, **kwargs):
        return self._model.stream(self._context, **kwargs)

    def ask(self, prompt: str) -> str:
        """Synchronously invoke the bound model with a single user prompt."""
        import asyncio
        from collections.abc import Mapping
        from concurrent.futures import ThreadPoolExecutor

        coro = self.invoke(messages=[{"role": "user", "content": str(prompt)}])
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            response = asyncio.run(coro)
        else:
            with ThreadPoolExecutor(max_workers=1) as pool:
                response = pool.submit(asyncio.run, coro).result()
        if isinstance(response, str):
            return response
        if isinstance(response, Mapping):
            return str(response.get("content", ""))
        return str(getattr(response, "content", response))
