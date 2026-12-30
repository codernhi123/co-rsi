# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for AgentWorker, ACPWorker, and HarnessCapabilities across registered harnesses."""

from __future__ import annotations

import pytest

from corsi.adapters.worker.agent import ACPWorker, AgentWorker
from corsi.harness.capabilities import HarnessCapabilities
from corsi.harness.registry import HARNESSES, harness

pytestmark = pytest.mark.unit


def _llm_config(model_api: str = "responses") -> dict:
    return {
        "model": "test-model",
        "api_base": "http://127.0.0.1:9999/v1",
        "api_key": "test-key",
        "model_api": model_api,
    }


def test_harness_capabilities_match_registry_declarations():
    expected_backends = {
        "sandbox_agent",
        "liteagent",
        "codex",
        "dsh",
        "claude",
        "dsh-source",
        "pi",
        "pi-source",
        "jiuwenswarm",
        "jiuwenswarm-source",
        "codex-source",
    }
    assert set(HARNESSES) == expected_backends

    for name, entry in HARNESSES.items():
        caps = entry.capabilities
        assert isinstance(caps, HarnessCapabilities), name
        assert caps.supports_target is bool(entry.target and entry.task), name
        assert caps.supports_worker is (entry.worker is not None), name
        assert caps.supports_session is (entry.worker is not None and entry.transport == "acp"), name
        assert caps.supports_source_build is (entry.artifact_mounts is not None), name
        assert caps.transport == ("command" if name == "sandbox_agent" else "acp"), name

    assert harness("sandbox_agent").capabilities == HarnessCapabilities(
        supports_target=True,
        supports_worker=False,
        supports_session=False,
        supports_source_build=False,
        transport="command",
    )
    assert harness("codex").capabilities == HarnessCapabilities(
        supports_target=True,
        supports_worker=True,
        supports_session=True,
        supports_source_build=False,
        transport="acp",
    )
    assert harness("codex-source").capabilities == HarnessCapabilities(
        supports_target=True,
        supports_worker=False,
        supports_session=False,
        supports_source_build=True,
        transport="acp",
    )
    assert harness("jiuwenswarm").capabilities == HarnessCapabilities(
        supports_target=True,
        supports_worker=True,
        supports_session=True,
        supports_source_build=False,
        transport="acp",
    )


@pytest.mark.parametrize("backend", ["codex", "claude", "dsh", "pi"])
def test_agent_worker_for_backend_builds_acp_worker(backend):
    worker = AgentWorker.for_backend(backend, _llm_config(), transport="acp")
    assert isinstance(worker, ACPWorker)
    assert worker.name == backend
    assert worker.transport_kind == "acp"


@pytest.mark.parametrize("backend", ["codex-source", "jiuwenswarm-source"])
def test_agent_worker_rejects_non_worker_harnesses(backend):
    with pytest.raises(ValueError, match="does not provide a Worker"):
        AgentWorker.for_backend(backend, _llm_config())


def test_agent_worker_for_backend_default_acp_and_codex_web_search_guard():
    worker = AgentWorker.for_backend("codex", _llm_config(), allow_web_search=False, max_turns=3)
    assert isinstance(worker, ACPWorker)
    assert worker.name == "codex"
    assert worker.transport_kind == "acp"
    with pytest.raises(ValueError, match="disabled web search"):
        AgentWorker.for_backend("codex", _llm_config(), allow_web_search=True)


def test_agent_worker_rejects_retired_interactive_env_harness():
    with pytest.raises(ValueError, match="was retired"):
        AgentWorker.for_backend("appworld", _llm_config())
