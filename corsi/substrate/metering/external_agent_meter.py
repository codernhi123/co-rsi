# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bound ModelCalls for aggregate native Agent invocations.

Receipts precede launch. The kernel collects receipts only after its executor
has proved termination, so a killed invocation cannot silently disappear.
"""

import hashlib
import threading
import time
import uuid
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path

from corsi.substrate.metering.llm_meter import CallContext, UsageMeter, serialize_call_context
from corsi.substrate.storage._archive_storage import durable_publish, encode_json, ensure_directory

external_agent_call = ContextVar("external_agent_call", default=None)


class _UnsupportedNativeStream:
    def __init__(self):
        self._closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._closed:
            raise StopAsyncIteration
        self._closed = True
        raise NotImplementedError("Native Agent calls return one aggregate result")

    async def aclose(self):
        self._closed = True


class BoundExternalAgent:
    def __init__(self, directory, configuration, client):
        self.directory = Path(directory)
        self.configuration, self.client = configuration, client
        self.context = CallContext(**configuration["context"])
        self.metering = (
            configuration["model"].get("client", {}).get("metering", getattr(client, "metering", "external"))
        )
        ensure_directory(self.directory / "usage")
        ensure_directory(self.directory / "usage-starts")
        self._meter_lock = threading.Lock()
        self.meter = UsageMeter(self.context.run_id, self._save, **configuration["meter"])
        self.meter.restore(configuration["facts"])

    def _save(self, fact):
        token = hashlib.sha256(fact["call_id"].encode()).hexdigest()
        durable_publish(self.directory / "usage" / f"{token}.json", encode_json(fact))

    async def invoke(self, **kwargs):
        with self._meter_lock:
            self.meter.check_budget()
        call_id = uuid.uuid4().hex
        token = hashlib.sha256(call_id.encode()).hexdigest()
        candidate_worker = self.configuration.get("candidate_worker")
        if candidate_worker is not None and kwargs.get("operation") == "edit":
            from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore

            store = SnapshotStore(
                Path(candidate_worker["run_root"]),
                FileRules(lambda _: True, "candidate-worker"),
                create=False,
            )
            snapshot = store.load(candidate_worker["snapshot_id"])
            kwargs = dict(kwargs)
            kwargs.setdefault("worker_snapshot_id", candidate_worker["snapshot_id"])
            kwargs.setdefault(
                "worker_source_files",
                {path: entry.content for path, entry in snapshot.files.items()},
            )
            if "entry" in candidate_worker:
                kwargs.setdefault("worker_entry", candidate_worker["entry"])
        call_snapshot = kwargs.get("worker_snapshot_id")
        if call_snapshot is not None and self.context.worker_snapshot_id is None:
            call_context = replace(self.context, worker_snapshot_id=call_snapshot)
        else:
            call_context = self.context
        receipt = dict(
            call_id=call_id,
            context=serialize_call_context(call_context),
            metering=self.metering,
            provider=self.configuration["model"]["provider"],
            model=self.configuration["model"]["model_name"],
        )
        durable_publish(self.directory / "usage-starts" / f"{token}.json", encode_json(receipt))
        started, result, error = time.monotonic(), None, None
        binding = external_agent_call.set((self.context.run_id, call_id))
        try:
            result = await self.client.invoke(**kwargs)
            return result
        except BaseException as exc:
            error = exc
            result = getattr(exc, "agent_result", None)
            raise
        finally:
            external_agent_call.reset(binding)
            observation = result.get("agent_usage") if isinstance(result, Mapping) else None
            if not isinstance(observation, Mapping):
                observation = {}
            from corsi.substrate.sandbox.audit import observed_model, role_totals, role_usage

            audit = result.get("upstream_gateway") if isinstance(result, Mapping) else None
            if not isinstance(audit, Mapping):
                audit = {}
            requests = audit.get("records") or ()
            roles = role_usage(requests)
            model = observation.get("model", receipt["model"])
            if any("model" in row for row in roles.values()):
                model = observed_model(requests, model)
            with self._meter_lock:
                self.meter.record(
                    call_id,
                    call_context,
                    role_totals(roles) if roles else observation.get("usage"),
                    provider=receipt["provider"],
                    model=model,
                    complete=error is None and observation.get("complete") is True,
                    elapsed=time.monotonic() - started,
                    automatic=True,
                    metering=self.metering,
                    granularity="aggregate",
                    call_count=observation.get("call_count"),
                    scope_id=self.context.scope_id,
                    normalization=self.configuration["model"].get("normalization"),
                    **({"role_usage": roles} if roles else {}),
                )

    def ask(self, prompt: str) -> str:
        """Synchronously invoke the bound external agent with a single user prompt."""
        import asyncio
        from concurrent.futures import ThreadPoolExecutor

        coro = self.invoke(operation="ask", messages=[{"role": "user", "content": str(prompt)}])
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
            for key in ("content", "output", "text"):
                value = response.get(key)
                if value is not None:
                    return str(value)
            return ""
        return str(getattr(response, "content", response))

    @staticmethod
    def stream(**kwargs):
        return _UnsupportedNativeStream()
