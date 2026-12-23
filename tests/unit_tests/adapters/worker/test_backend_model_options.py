# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The artifact Worker runs with the published LiteAgent configuration contract."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from corsi.adapters.worker.native_edit import call_backend
from corsi.harness.liteagent import LiteAgent


def test_worker_applies_supported_backend_model_options(monkeypatch, tmp_path):
    for key, value in {
        "MODEL_NAME": "test-model",
        "OPENAI_API_KEY": "test-key",
        "OPENAI_BASE_URL": "http://unused.invalid",
    }.items():
        monkeypatch.setenv(key, value)
    seen = []

    async def model_free_run(self, prompt, working_dir=None, *, enable_file_tools=False):
        seen.append(self.config)
        assert enable_file_tools and working_dir == tmp_path
        return SimpleNamespace(output="done", status="finished", error_message=None, usage={}, trace_events=[])

    monkeypatch.setattr(LiteAgent, "run", model_free_run)
    output, audit = asyncio.run(
        call_backend("liteagent", "Diagnose", tmp_path, tmp_path / "resources", [".diagnosis/REPORT.md"], 30)
    )
    assert output == "done" and audit["status"] == "finished"
    assert seen[0]["llm"]["max_tokens"] == 32000


@pytest.mark.parametrize("backend", ["liteagent"])
def test_native_worker_keeps_complete_intermediate_file_after_model_failure(tmp_path, monkeypatch, backend):
    from corsi.adapters.worker import native_edit

    workspace, state = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir()
    state.mkdir()
    product = workspace / "harness.json"
    product.write_text('{"version":0}')
    prompt = tmp_path / "TASK.md"
    prompt.write_text("Edit only harness.json; produce complete intermediate versions.")

    async def failed_call(actual, prompt, root, resources, editable, seconds):
        assert actual == backend
        product.write_text('{"version":1}')
        return "", dict(status="error", error="output limit reached", usage={})

    monkeypatch.setattr(native_edit, "call_backend", failed_call)
    asyncio.run(
        native_edit.edit(
            SimpleNamespace(
                workspace=workspace,
                state_dir=state,
                prompt_file=prompt,
                tools_file=None,
                seconds=30,
                backend=backend,
                editable=["harness.json"],
                agent_id="a",
            )
        )
    )
    assert json.loads(product.read_text())["version"] == 1
    audit = json.loads((state / "native-worker.json").read_text())
    assert audit["stopped"] is True and audit["turns"][0]["status"] == "error"


@pytest.mark.parametrize("settings,expected", [({}, 32000), ({"max_tokens": None}, None)])
def test_task_file_controls_output_limit_without_changing_worker_default(tmp_path, monkeypatch, settings, expected):
    from corsi.adapters.worker import native_edit

    workspace, state = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir()
    state.mkdir()
    (workspace / "worker.json").write_text(json.dumps(settings))
    prompt = tmp_path / "TASK.md"
    prompt.write_text("Edit only harness.json.")

    async def call(backend, prompt, work, resources, editable, seconds, *, max_tokens=32000):
        assert max_tokens == expected
        return '{"done":true}', dict(status="finished", error=None)

    monkeypatch.setattr(native_edit, "call_backend", call)
    asyncio.run(
        native_edit.edit(
            SimpleNamespace(
                workspace=workspace,
                state_dir=state,
                prompt_file=prompt,
                tools_file="worker.json",
                seconds=30,
                backend="liteagent",
                editable=["harness.json"],
                agent_id="a",
            )
        )
    )
    assert json.loads((state / "native-worker.json").read_text())["stopped"]
