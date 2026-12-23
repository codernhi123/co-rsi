# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Public Worker selection, trusted Task workspace and Scope writeback."""

import asyncio
import base64
from pathlib import Path

import pytest
import yaml

from corsi.adapters.shared import backends
from corsi.adapters.shared.task_entry import prepare_task
from corsi.adapters.worker import jiuwenswarm as container_entry
from corsi.adapters.worker.client import AgentClient
from corsi.adapters.worker.jiuwenswarm import JiuwenSwarmBrokerWorker
from corsi.adapters.worker.jiuwenswarm import worker as native
from corsi.adapters.worker.workspace.staging import ScopeSpec
from corsi.substrate.metering.external_usage import UsageStats
from tests.unit_tests.harness.jiuwenswarm.broker_payload import llm


def test_factory_defaults_and_frozen_broker_configuration(tmp_path, monkeypatch):
    references = []

    def resolve(reference):
        references.append(reference)
        return lambda model, **options: options

    monkeypatch.setattr(backends, "resolve", resolve)
    for execution in (None, "process", "broker"):
        result = backends.create_worker(llm(), "jiuwenswarm", worker_execution=execution)
        assert "worker_execution" not in result
    assert references == [
        "corsi.adapters.worker.jiuwenswarm:JiuwenSwarmBrokerWorker",
        "corsi.adapters.worker.jiuwenswarm:JiuwenSwarmWorker",
        "corsi.adapters.worker.jiuwenswarm:JiuwenSwarmBrokerWorker",
    ]
    config = dict(backend="jiuwenswarm", worker_execution="broker")
    with pytest.raises(ValueError, match="container_image"):
        AgentClient.normalize_config(config, base_dir=tmp_path)
    config.update(container_image="fixture:jiuwen", model_only_network=True, trusted_model_gateway=True)
    normalized = AgentClient.normalize_config(config, base_dir=tmp_path)
    assert normalized["worker_execution"] == "broker"
    assert normalized["source_dir"] is None and normalized["python_executable"] is None
    with pytest.raises(ValueError, match="trusted native profile"):
        JiuwenSwarmBrokerWorker(llm(), prompt_profile="qa_text_v1")


@pytest.mark.parametrize("outside", [True])
def test_broker_edits_verify_scope_before_writeback(tmp_path, monkeypatch, outside):
    from corsi.adapters.worker import container

    root = tmp_path / "checkout"
    root.mkdir()
    (root / "prompt.txt").write_text("before")
    (root / "readonly.txt").write_text("fixed")

    async def run_task(adapter, stage, prompt, context, *, worker_operation, worker_scope):
        assert worker_operation == "edit"
        (stage / "prompt.txt").write_text("after")
        (stage / ("readonly.txt" if outside else "new.txt")).write_text("new")
        return "edited", [], UsageStats(), None

    monkeypatch.setattr(container, "run_task", run_task)
    worker = JiuwenSwarmBrokerWorker(
        llm(), container_image="fixture:jiuwen", model_only_network=True, trusted_model_gateway=True
    )
    scope = ScopeSpec(["prompt.txt", "new.txt"], ["readonly.txt"], [])
    if outside:
        with pytest.raises(ValueError, match="outside editable scope"):
            asyncio.run(worker.aedit(root, "edit", scope))
        assert (root / "prompt.txt").read_text() == "before"
    else:
        assert asyncio.run(worker.aedit(root, "edit", scope)) == ["new.txt", "prompt.txt"]
        assert (root / "prompt.txt").read_text() == "after"
        assert (root / "new.txt").read_text() == "new"
    assert (root / "readonly.txt").read_text() == "fixed"


def test_task_uses_trusted_template_not_candidate_agent(tmp_path, monkeypatch):

    observed = []

    async def run_task(adapter, harness, prompt, stage):
        observed.append(Path(stage))
        assert harness != stage
        assert yaml.safe_load((harness / "agent.yaml").read_text()) == {
            "mode": "agent.work.normal",
            "tools": ["read_file", "write_file"],
            "skills": [],
        }
        assert (stage / "agent.yaml").read_bytes() == b"untrusted candidate config"
        (stage / "new.txt").write_text("edited")
        return "done", [], UsageStats(), None

    monkeypatch.setattr(native.JiuwenSwarmAdapter, "arun_task", run_task)
    payload = dict(
        config=llm(),
        worker_operation="edit",
        question="change",
        max_turns=3,
        files={"agent.yaml": base64.b64encode(b"untrusted candidate config").decode()},
    )
    with prepare_task(payload, export_root=tmp_path, temporary_root=tmp_path) as task:
        options, question, resources, working, private, _ = task
        assert resources == working == tmp_path / "workspace"
        result = container_entry.execute_worker(
            options,
            question,
            working,
            dict(source_dir="fixed", python_executable="fixed-python"),
            30,
        )
    assert private is None
    assert result["output"] == "done" and observed == [tmp_path / "workspace"]
    assert (observed[0] / "new.txt").read_text() == "edited"


@pytest.mark.parametrize("operation", ["ask", "edit"])
def test_task_prompt_matches_native_tools_for_the_worker_operation(tmp_path, monkeypatch, operation):
    working = tmp_path / "workspace"
    working.mkdir()
    (working / "agent.yaml").write_text("untrusted candidate config")
    observed = {}

    async def run_task(adapter, harness, instruction, stage):
        observed.update(
            system=(harness / "prompts/system.md").read_text(encoding="utf-8"),
            tools=yaml.safe_load((harness / "agent.yaml").read_text(encoding="utf-8"))["tools"],
            active_tools=adapter.allowed_tools,
            same_workspace=stage == working,
            instruction=instruction,
        )
        return "done", [], UsageStats(), None

    monkeypatch.setattr(native.JiuwenSwarmAdapter, "arun_task", run_task)
    payload = dict(config=llm(), worker_operation=operation, max_turns=1)
    result = container_entry.execute_worker(
        payload,
        "Use the CO-RSI workspace protocol.",
        working,
        dict(source_dir="fixed", python_executable="fixed-python"),
        30,
    )
    assert result["output"] == "done" and result["error"] is None
    assert observed["instruction"] == "Use the CO-RSI workspace protocol."
    system = observed["system"]
    assert "untrusted candidate config" not in system
    assert "Do not use shell or delegate." in system
    if operation == "ask":
        assert not observed["tools"] and not observed["active_tools"]
        assert not observed["same_workspace"]
        assert "Use file excerpts and diffs supplied in the conversation as evidence." in system
        assert "return the specified JSON actions as ordinary response text." in system
        assert "CO-RSI handles those requests outside this Agent" in system
        assert "use native read_file and write_file" not in system
    else:
        assert observed["tools"] == ["read_file", "write_file"]
        assert observed["active_tools"] == {"read_file", "write_file"}
        assert observed["same_workspace"]
        assert "For file edits, use native read_file and write_file" in system
        assert "You may create requested files. Deletion is unsupported" in system
        assert "JSON actions" not in system


@pytest.mark.parametrize("failure", ["cancel", "timeout", "reported"])
def test_broker_failure_or_cancellation_never_writes_back(tmp_path, monkeypatch, failure):
    from corsi.adapters.worker import container

    (tmp_path / "editable.txt").write_text("before")

    async def run_task(adapter, stage, *args, **kwargs):
        (stage / "editable.txt").write_text("uncommitted")
        if failure == "cancel":
            raise asyncio.CancelledError()
        if failure == "timeout":
            raise TimeoutError("expired")
        return "failed", [], UsageStats(), "gateway rejected execution"

    monkeypatch.setattr(container, "run_task", run_task)
    worker = JiuwenSwarmBrokerWorker(
        llm(), container_image="fixture:jiuwen", model_only_network=True, trusted_model_gateway=True
    )
    expected = asyncio.CancelledError if failure == "cancel" else RuntimeError
    with pytest.raises(expected):
        asyncio.run(worker.aedit(tmp_path, "edit", ScopeSpec(["editable.txt"], [], [])))
    assert (tmp_path / "editable.txt").read_text() == "before"
    assert not worker.records[-1]["committed"]
    assert not worker.records[-1]["written_paths"]


@pytest.mark.parametrize(
    "field,value",
    [("prompt_profile", "qa_text_v1")],
)
def test_target_profile_never_becomes_a_worker_option(tmp_path, field, value):
    with pytest.raises(ValueError, match="Worker option|trusted native profile"):
        AgentClient.normalize_config(dict(backend="jiuwenswarm", **{field: value}), base_dir=tmp_path)
