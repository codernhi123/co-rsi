# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unified ACP continuous session driver and extension contract tests."""

import sys

import pytest

from corsi.adapters.worker.continuous_session.driver import DriverCapabilities, SessionDriver
from corsi.adapters.worker.continuous_session.manager import SessionManager
from corsi.adapters.worker.continuous_session.registry import (
    builtin_driver,
    driver_sources,
    resolve_driver,
)


@pytest.fixture
def extension(tmp_path, monkeypatch):
    path = tmp_path / "continuous_session_test_extension.py"
    path.write_text("""from pathlib import Path
from corsi.adapters.worker.continuous_session.driver import DriverCapabilities, SessionDriver
from corsi.adapters.worker.continuous_session.manager import TURN_IDENTITY, write_json
class FakeDriver(SessionDriver):
    backend = "fake-agent"
    capabilities = DriverCapabilities(True, False, False, True)
    def normalize_config(self, config):
        if config:
            raise ValueError("No settings are accepted")
        return {}
    def run_turn(self, turn, workspace, prompt_file, state_dir):
        session = turn.get("previous_session_id") or "same-native-session"
        receipt = {key: turn[key] for key in TURN_IDENTITY}
        write_json(Path(turn["receipt_path"]), dict(receipt, status="completed", dispatched=True,
                   safe_to_resume=True, native_session_id=session))
        return {"native_session_id": session}
""")
    monkeypatch.syspath_prepend(str(tmp_path))
    yield {"module": path.stem, "name": "FakeDriver"}, path
    sys.modules.pop(path.stem, None)


@pytest.mark.parametrize("backend", ["liteagent", "codex", "claude", "pi", "dsh", "jiuwenswarm"])
def test_all_acp_worker_harnesses_use_unified_acp_session_driver(backend):
    expected = {
        "module": "corsi.adapters.worker.continuous_session.acp_driver",
        "name": "AcpSessionDriver",
    }
    assert builtin_driver(backend) == expected
    driver, adapter = resolve_driver(backend)
    assert adapter == expected
    assert driver.backend == backend


@pytest.mark.parametrize(
    "backend",
    ["codex-source", "jiuwenswarm-source", "dsh-source", "pi-source", "command", "unknown"],
)
def test_non_acp_worker_harnesses_have_no_builtin_session_driver(backend):
    assert builtin_driver(backend) is None
    with pytest.raises(ValueError, match="No session adapter is enabled"):
        resolve_driver(backend)


def test_extension_can_resume_two_turns_without_core_backend_branch(tmp_path, extension):
    spec, path = extension
    driver, resolved = resolve_driver("fake-agent", spec)
    assert resolved == spec and isinstance(driver, SessionDriver)
    assert driver.normalize_config({}) == {}
    driver.capabilities.validate_policy("best_effort")
    manager = SessionManager(
        str(tmp_path / "session"),
        scope_id="0123456789abcdef",
        binding="a" * 64,
        backend="fake-agent",
    )
    sessions = []
    for i in range(2):
        with manager.turn(attempt_id=f"attempt-{i}", parent_snapshot=str(i) * 64) as lease:
            result = driver.run_turn(lease.turn, tmp_path, tmp_path / "TASK.md", tmp_path)
            sessions.append(result["native_session_id"])
            lease.validate_delivery()
    assert sessions == ["same-native-session", "same-native-session"]
    assert driver_sources(driver) == (path.resolve(),)


@pytest.mark.parametrize("spec", [{"module": "os", "name": "path"}])
def test_invalid_extension_contract_is_rejected(extension, spec):
    with pytest.raises(ValueError):
        resolve_driver("fake-agent", spec)
    ext_spec, _ = extension
    with pytest.raises(ValueError, match="backend or capabilities"):
        resolve_driver("another-agent", ext_spec)


@pytest.mark.parametrize("backend", ["../../driver"])
def test_invalid_backend_is_rejected(backend):
    with pytest.raises(ValueError, match="backend name"):
        resolve_driver(backend)


def test_runtime_dependency_sources_are_checked(tmp_path, extension):
    spec, path = extension
    driver, _ = resolve_driver("fake-agent", spec)
    extra = tmp_path / "runtime.txt"
    extra.write_text("frozen implementation")

    def implementation_files():
        return (extra,)

    driver.implementation_files = implementation_files
    assert set(driver_sources(driver)) == {path.resolve(), extra.resolve()}
    extra.unlink()
    with pytest.raises(ValueError, match="implementation file is missing"):
        driver_sources(driver)


@pytest.mark.parametrize(
    "capabilities,policy,error",
    [
        (DriverCapabilities(False, True, True, True), "best_effort", "cannot resume"),
        (DriverCapabilities(True, False, True, True), "full_required", "full uncompressed"),
    ],
)
def test_unsupported_history_policy_is_rejected_before_dispatch(capabilities, policy, error):
    DriverCapabilities(True, True, True, True).validate_policy("full_required")
    with pytest.raises(ValueError, match=error):
        capabilities.validate_policy(policy)


@pytest.mark.usefixtures("local_component_checks")
def test_shipped_recipe_fragment_resolves_jiuwen_without_dispatch(recipe_config, tmp_path):
    from corsi.kernel.recipe import normalize_recipe
    from tests.unit_tests.adapters.worker.continuous_session.session_inputs import recipe_with_continuous_session

    config = recipe_with_continuous_session(recipe_config, tmp_path)
    recipe = normalize_recipe(config, base_dir=tmp_path)
    binding = recipe.config["orchestrator"]["operators"]["optimize"]
    implementation = recipe.implementations["orchestrator.operators.optimize"]
    assert binding["module"] == "corsi.orchestration.operator.optimize.agentic_mutator"
    assert binding["name"] == "AgenticMutator"
    assert implementation["retry_safe"] is False
    assert binding["config"]["session"]["backend"] == "jiuwenswarm"
    assert not (tmp_path / "conversation").exists()
    assert not (tmp_path / "model.jsonl").exists()


def test_acp_driver_restores_frozen_binding(tmp_path):
    from corsi.adapters.worker.continuous_session.turn import normalize_session

    _, current = resolve_driver("jiuwenswarm")
    session = dict(
        directory=str(tmp_path),
        scope_id="archive-scope-0001",
        backend="jiuwenswarm",
        model="fixture",
        input_fingerprint="a" * 64,
        adapter=current,
        driver=dict(
            api_key_env="TEST_KEY",
            base_url_env="TEST_URL",
            model_env="MODEL_NAME",
        ),
    )
    frozen = normalize_session(session, base_dir=None)
    assert frozen["adapter"] == current
    assert normalize_session(frozen, base_dir=None) == frozen
    with pytest.raises(ValueError, match="implementation changed"):
        normalize_session(dict(frozen, bundle_digest="0" * 64), base_dir=None)


def test_container_continuous_session_is_rejected(tmp_path):
    from corsi.adapters.worker.continuous_session import turn as session_worker
    from corsi.orchestration.operator.optimize.agentic_mutator import AgenticMutator

    config = dict(
        timeout=60,
        sandbox=dict(profile="container", image="python:3.12-slim", gateway_ref="fixture"),
        session=dict(
            enabled=True,
            directory=str(tmp_path / "conversation"),
            scope_id="0123456789abcdef",
            backend="jiuwenswarm",
            model="fixture",
            input_fingerprint="a" * 64,
            driver=dict(api_key_env="TEST_KEY", base_url_env="TEST_URL"),
        ),
    )
    with pytest.raises(ValueError, match="retired"):
        AgenticMutator.normalize_config(config, base_dir=tmp_path)
    with pytest.raises(ValueError, match="retired"):
        session_worker.configure(dict(config), base_dir=tmp_path)
