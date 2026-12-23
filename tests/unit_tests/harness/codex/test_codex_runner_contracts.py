# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated Codex runner timeout preservation and scoped layout validation contracts."""

import asyncio
import json

import pytest

from corsi.harness.codex import SEED, runner
from corsi.harness.codex import validate_scoped_resources as validate_package
from corsi.harness.codex.source import validate_scoped_resources as validate_source


def test_timeout_is_nonempty_and_preserves_partial_native_events(tmp_path, monkeypatch):
    class TimeoutRun:
        stdout = json.dumps(dict(type="thread.started", thread_id="fixture")).encode() + b"\n"

        async def execute(self, *args, **kwargs):
            raise TimeoutError()

    monkeypatch.setattr(runner, "ProcessRun", TimeoutRun)
    answer, steps, usage, error = asyncio.run(
        runner.CodexAdapter(
            dict(model_name="fixture", api_key="fixture-key", base_url="http://fixture.invalid", model_api="responses")
        ).arun_task(SEED, "fixture", tmp_path)
    )
    assert not answer and error.startswith("TimeoutError:") and usage.usage_unknown
    assert steps[0]["record"] == dict(type="thread.started", thread_id="fixture")


def test_core_files_require_codex_source_backend():
    files = {"codex-rs/core/src/session/mod.rs": b"mod runner;"}
    validate_source(files, set())
    with pytest.raises(ValueError):
        validate_package(files, set())
