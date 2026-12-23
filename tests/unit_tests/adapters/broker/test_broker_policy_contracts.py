# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated broker preflight, web-search policy, and agent skill selection contracts."""

import asyncio
import json
from types import SimpleNamespace

import pytest
import yaml

from corsi.harness.codex import materialize_benchmark as materialize_codex_benchmark
from corsi.harness.codex.runner import CodexAdapter
from corsi.harness.jiuwenswarm import materialize_benchmark as materialize_jiuwen_benchmark


def test_jiuwen_broker_preflight_needs_model_reference_without_local_docker_or_provider_key(
    monkeypatch,
):
    from corsi.application.doctor import environment_checks

    monkeypatch.setenv("MODEL_NAME", "fixture-model")
    monkeypatch.delenv("JIUWEN_TEST_KEY_UNSET", raising=False)
    monkeypatch.delenv("JIUWEN_TEST_URL_UNSET", raising=False)
    monkeypatch.setattr("corsi.application.doctor.shutil.which", lambda name: None)
    config = dict(
        target=dict(
            adapter=dict(
                module="corsi.adapters.target.harness.legacy",
                name="SnapshotHarness",
                config=dict(
                    backend="jiuwenswarm",
                    container_image="fixture:jiuwen",
                    model_env="MODEL_NAME",
                    api_key_env="JIUWEN_TEST_KEY_UNSET",
                    base_url_env="JIUWEN_TEST_URL_UNSET",
                ),
            )
        ),
        loop=dict(max_attempts=0),
    )
    checks = {item["id"]: item for item in environment_checks(config, include_host=False)}
    assert checks["model.credentials"]["status"] == "pass"
    assert checks["model.credentials"]["evidence"] == {"MODEL_NAME": True}
    assert checks["container.runtime"]["status"] == "warn"
    assert "Broker" in checks["container.runtime"]["reason"]


@pytest.mark.parametrize("allowed", [False, True])
def test_search_policy_crosses_broker_payload(tmp_path, monkeypatch, allowed):
    from corsi.adapters.shared import broker_task as broker_target
    from corsi.substrate.sandbox.payload import decode_files

    source = materialize_codex_benchmark(tmp_path / "source")
    captured = []

    class CapturedRequestError(Exception):
        pass

    class Client:
        @staticmethod
        def execute(request, **kwargs):
            captured.append(json.loads(decode_files(request["files"])["corsi-task-request.json"]))
            raise CapturedRequestError

    monkeypatch.setattr(broker_target, "client_from_environment", Client)
    adapter = CodexAdapter(
        dict(model_name="test", api_key="fixture", base_url="http://provider.invalid/v1"),
        container_image="local:test",
        model_only_network=True,
        trusted_model_gateway=True,
        upstream_stream=True,
        allow_web_search=allowed,
    )
    with pytest.raises(CapturedRequestError):
        adapter.run_task(source, "Question with supplied context.", tmp_path)
    assert captured[0]["allow_web_search"] is allowed
    assert captured[0]["backend"] == "codex"


def test_formal_broker_uses_agent_selection_without_fixed_skill_name(tmp_path, monkeypatch):
    from corsi.adapters.shared import broker_task as broker_target

    source = materialize_jiuwen_benchmark(tmp_path / "source", profile="resources")
    old = next((source / "skills").iterdir())
    old.rename(source / "skills/format_rules")
    skill = source / "skills/format_rules/SKILL.md"
    skill.write_text("---\nname: format_rules\ndescription: Format.\n---\nPublic format.\n")
    (source / "agent.yaml").write_text(
        yaml.safe_dump(dict(mode="agent.work.normal", tools=["read_file"], skills=["format_rules"]))
    )

    class ReachedTransportError(Exception):
        pass

    def stop():
        raise ReachedTransportError()

    monkeypatch.setattr(broker_target, "client_from_environment", stop)
    adapter = SimpleNamespace(
        name="jiuwenswarm",
        prompt_profile="qa_skill_v1",
        timeout=5,
        llm_config=dict(api_key="placeholder", base_url="http://localhost", model_name="local", max_tokens=32),
        gateway_reasoning_effort=None,
        max_turns=3,
        max_calls=4,
        upstream_stream=True,
        container_image="test-image",
    )
    with pytest.raises(ReachedTransportError):
        asyncio.run(broker_target.run_task(adapter, source, "Public question"))
    adapter.prompt_profile = "qa_text_v1"
    with pytest.raises(ValueError, match="policy"):
        asyncio.run(broker_target.run_task(adapter, source, "Public question"))
