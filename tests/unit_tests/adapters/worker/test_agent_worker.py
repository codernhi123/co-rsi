# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for AgentWorker and HarnessCapabilities across registered harnesses."""

import pytest

from corsi.adapters.shared.backends import create_worker
from corsi.adapters.worker.agent import AgentWorker
from corsi.adapters.worker.container import ContainerWorker
from corsi.harness.capabilities import HarnessCapabilities
from corsi.harness.registry import HARNESSES, harness, resolve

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
        assert caps.supports_session is (entry.session_driver is not None), name
        assert caps.supports_source_build is (entry.artifact_mounts is not None), name

    assert harness("codex").capabilities == HarnessCapabilities(
        supports_target=True,
        supports_worker=True,
        supports_session=False,
        supports_source_build=False,
    )
    assert harness("codex-source").capabilities == HarnessCapabilities(
        supports_target=True,
        supports_worker=False,
        supports_session=False,
        supports_source_build=True,
    )
    assert harness("jiuwenswarm").capabilities == HarnessCapabilities(
        supports_target=True,
        supports_worker=True,
        supports_session=True,
        supports_source_build=False,
    )


@pytest.mark.parametrize(
    ("backend", "expected_label"),
    [
        ("claude", "Claude Code"),
        ("dsh", "DSH"),
        ("pi", "Pi"),
    ],
)
def test_create_worker_builds_unified_agent_worker_for_container_backends(backend, expected_label):
    entry = harness(backend)
    adapter_cls = resolve(entry.task)
    worker = create_worker(
        _llm_config(entry.wire_api or "chat_completions"),
        backend=backend,
        timeout=300,
        container_image="worker-image:latest",
        upstream_stream=True,
        max_calls=5,
        runtime_identity=adapter_cls.release_identity(),
    )
    assert isinstance(worker, AgentWorker)
    assert isinstance(worker, ContainerWorker)
    assert worker.worker_label == expected_label
    assert worker.harness.container_image == "worker-image:latest"


def test_create_worker_builds_codex_agent_worker_and_preserves_options():
    worker = create_worker(
        _llm_config("responses"),
        backend="codex",
        container_image="codex-image:latest",
        model_only_network=True,
        trusted_model_gateway=True,
        upstream_stream=True,
        allow_web_search=False,
        timeout=300,
        max_calls=11,
    )
    assert isinstance(worker, AgentWorker)
    assert isinstance(worker, ContainerWorker)
    assert worker.worker_label == "Codex"
    assert worker.container_image == "codex-image:latest"
    assert worker.allow_web_search is False
    assert worker.max_calls == 11


def test_codex_agent_worker_enforces_broker_image_and_disabled_web_search():
    with pytest.raises(ValueError, match="Codex Worker requires"):
        AgentWorker.for_backend("codex", _llm_config("responses"), container_image="")

    with pytest.raises(ValueError, match="Codex Worker requires"):
        AgentWorker.for_backend(
            "codex",
            _llm_config("responses"),
            container_image="codex-image:latest",
            model_only_network=True,
            trusted_model_gateway=True,
            upstream_stream=True,
            allow_web_search=True,
        )


@pytest.mark.parametrize("backend", ["codex-source", "jiuwenswarm-source"])
def test_agent_worker_rejects_non_worker_harnesses(backend):
    with pytest.raises(ValueError, match="does not provide a Worker"):
        AgentWorker.for_backend(backend, _llm_config())


def test_agent_worker_rejects_retired_interactive_env_harness():
    with pytest.raises(ValueError, match="was retired"):
        AgentWorker.for_backend("appworld", _llm_config())
