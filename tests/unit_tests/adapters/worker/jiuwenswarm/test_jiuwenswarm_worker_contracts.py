# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated JiuwenSwarm worker gateway options and method-scope enforcement contracts."""

import asyncio
from contextlib import contextmanager

import pytest
import yaml

from corsi.adapters.worker.client import AgentClient
from corsi.application.experiment import load_experiment
from corsi.application.harness import effective_worker
from corsi.harness.harness_options import native_options
from tests.unit_tests.adapters.jiuwenswarm_options import native
from tests.unit_tests.run.experiment_configurations import write_config


def test_worker_gateway_options_are_not_forwarded_to_native_worker():
    config = AgentClient.normalize_config(
        native(upstream_stream=True, max_calls=4, max_turns=1, reasoning_effort="high"),
        base_dir=None,
    )
    assert set(native_options(config)) == {
        "max_turns",
        "timeout",
        "source_dir",
        "python_executable",
    }
    with pytest.raises(ValueError, match="cannot use host runtime paths"):
        AgentClient.normalize_config(
            native(
                container_image="fixture:jiuwen",
                model_only_network=True,
                trusted_model_gateway=True,
            ),
            base_dir=None,
        )


@pytest.mark.parametrize("cancelled", [False, True])
def test_worker_settles_gateway_before_overwriting_native_receipt(monkeypatch, cancelled):
    from corsi.adapters.worker import streaming as streaming_worker

    llm = dict(
        api_key="private-test-key",
        base_url="http://fixture.invalid/v1",
        model_name="fixture-model",
        max_tokens=128,
    )
    monkeypatch.setattr("corsi.adapters.worker.client.native_llm", lambda config: llm)
    observed = {}

    @contextmanager
    def gateway(config, max_calls, timeout, **options):
        observed.update(max_calls=max_calls, **options)
        audit = dict(records=[], violations=[])
        try:
            yield dict(config, api_key="placeholder"), audit
        finally:
            # These arrive only during bounded exit, after the native result.
            audit["records"].extend(
                [dict(usage=dict(prompt_tokens=4, completion_tokens=2, total_tokens=6), error=None)] * 2
            )

    monkeypatch.setattr(streaming_worker, "worker_gateway", gateway)
    client = AgentClient(**native(upstream_stream=True, max_calls=4, max_turns=1, reasoning_effort="high"))

    async def invoke(routed, *args):
        assert set(routed) == {"api_key", "base_url", "model_name", "max_tokens"}
        result = dict(
            output="42",
            files={},
            error=None,
            records=[dict(execution_completed=True, error=None)],
            agent_usage=dict(usage=dict(input_tokens=999, output_tokens=999), call_count=99),
        )
        if cancelled:
            result["error"] = "cancelled"
            error = asyncio.CancelledError()
            error.agent_result = result
            raise error
        return result

    monkeypatch.setattr(client, "_invoke_worker", invoke)
    if cancelled:
        with pytest.raises(asyncio.CancelledError) as error:
            asyncio.run(client.invoke(instruction="Return 42"))
        result = error.value.agent_result
    else:
        result = asyncio.run(client.invoke(instruction="Return 42"))
    assert result["agent_usage"]["usage"] == dict(input_tokens=8, output_tokens=4)
    assert result["agent_usage"]["call_count"] == 2
    assert result["agent_usage"]["complete"] is (not cancelled)
    assert observed == dict(max_calls=4, downstream_sse=True)
    assert llm["api_key"] not in str(result)


@pytest.mark.parametrize("kind", ["llm"])
def test_jiuwen_worker_rejects_the_other_harness_type_selector(tmp_path, kind):
    path = tmp_path / "invalid.yaml"
    message = r"(?:agent\.)?worker\.type.*retired FlashRSI Worker"
    write_config(path, mode="evolution", harness="jiuwenswarm", dataset="sampled")
    config = yaml.safe_load(path.read_text())
    config["worker"]["type"] = kind
    path.write_text(yaml.safe_dump(config))
    with pytest.raises(ValueError, match=message):
        load_experiment(path)
    with pytest.raises(ValueError, match=message):
        effective_worker("jiuwenswarm", options=dict(type=kind))


@pytest.mark.parametrize("operation", ["add"])
def test_untyped_liteagent_worker_preserves_jiuwen_existing_file_scope(tmp_path, operation):
    from corsi.adapters.worker.liteagent import LiteAgentWorker
    from corsi.adapters.worker.workspace.staging import ScopeSpec

    root = tmp_path / "files"
    prompt = root / "prompts/system.md"
    prompt.parent.mkdir(parents=True)
    prompt.write_bytes(b"initial instruction")

    class BreakingWorker(LiteAgentWorker):
        async def invoke_record(self, text, record, stage=None):
            if operation == "add":
                (stage / "unexpected.txt").write_bytes(b"outside declared existing file")
            else:
                (stage / "prompts/system.md").unlink()
            return "changed"

    worker = BreakingWorker({})
    with pytest.raises(ValueError):
        asyncio.run(worker.aedit(root, "edit the instruction", ScopeSpec(["prompts/system.md"], [], [])))
    changed = "unexpected.txt" if operation == "add" else "prompts/system.md"
    assert worker.records[-1]["staged_changed_paths"] == [changed]
    assert prompt.read_bytes() == b"initial instruction" and not (root / "unexpected.txt").exists()
