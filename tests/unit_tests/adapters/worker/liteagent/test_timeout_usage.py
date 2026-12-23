# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A cancelled Worker retains the provider receipt and leaves its source alone."""

import asyncio
from threading import Event

import pytest

from corsi.adapters.worker.liteagent import LiteAgentWorker
from corsi.adapters.worker.workspace.staging import ScopeSpec
from tests.support.liteagent_http import provider


def test_worker_cancel_keeps_trusted_attempts_and_discards_edits(tmp_path):
    source = tmp_path / "editable.txt"
    source.write_text("original")
    held, release = Event(), Event()

    def delay(response):
        if len(calls) == 2:
            held.set()
            release.wait(15)

    async def edit(worker):
        operation = asyncio.create_task(worker.aedit(tmp_path, "edit", ScopeSpec(["editable.txt"], [], [])))
        try:
            assert await asyncio.to_thread(held.wait, 15)
            operation.cancel()
            with pytest.raises(asyncio.CancelledError):
                await operation
        finally:
            release.set()

    with provider(editing=True, transform=delay) as (config, calls):
        worker = LiteAgentWorker(config, timeout=30)
        asyncio.run(edit(worker))
    assert source.read_text() == "original"
    record = worker.records[0]
    assert record["usage"].llm_calls == 2
    assert record["usage"].total_tokens == 6
    assert record["usage"].usage_unknown and not record["committed"]
    assert record["staged_changed_paths"] == ["editable.txt"]
