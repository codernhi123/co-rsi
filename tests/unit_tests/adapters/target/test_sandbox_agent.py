# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for SandboxAgentTarget configuration and tool_mount wiring."""

from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from corsi.adapters.target import sandbox_agent as sandbox_agent_mod
from corsi.adapters.target.sandbox_agent import SandboxAgentTarget
from corsi.contracts.benchmark import AdapterError
from corsi.contracts.evaluation import ExecutionUncertain

pytestmark = pytest.mark.unit


def test_normalize_config_validates_optional_tool_mount(tmp_path: Path) -> None:
    cfg_none = SandboxAgentTarget.normalize_config({"agent_argv": ["sh", "-c", "true"]}, base_dir=tmp_path)
    assert cfg_none["tool_mount"] is None

    tools_dir = tmp_path / "harness-tools"
    tools_dir.mkdir()
    cfg_valid = SandboxAgentTarget.normalize_config(
        {"agent_argv": ["sh", "-c", "true"], "tool_mount": str(tools_dir)},
        base_dir=tmp_path,
    )
    assert cfg_valid["tool_mount"] == str(tools_dir.resolve())

    with pytest.raises(ValueError, match="absolute directory"):
        SandboxAgentTarget.normalize_config(
            {"agent_argv": ["sh", "-c", "true"], "tool_mount": "relative/tools"},
            base_dir=tmp_path,
        )

    with pytest.raises(ValueError, match="existing directory"):
        SandboxAgentTarget.normalize_config(
            {"agent_argv": ["sh", "-c", "true"], "tool_mount": str(tmp_path / "missing")},
            base_dir=tmp_path,
        )

    regular_file = tmp_path / "not_a_dir"
    regular_file.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="existing directory"):
        SandboxAgentTarget.normalize_config(
            {"agent_argv": ["sh", "-c", "true"], "tool_mount": str(regular_file)},
            base_dir=tmp_path,
        )


def test_acquire_runtime_passes_tool_mount_to_docker_backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tools_dir = tmp_path / "harness-tools"
    tools_dir.mkdir()
    captured: dict[str, Any] = {}

    class _FakeBackend:
        def capabilities(self):
            raise AssertionError("capabilities should not be called in no-network mode")

    def _fake_create_backend(name: str, **kwargs: Any) -> _FakeBackend:
        captured["name"] = name
        captured["kwargs"] = dict(kwargs)
        return _FakeBackend()

    monkeypatch.setattr(sandbox_agent_mod, "create_backend", _fake_create_backend)
    monkeypatch.setattr(sandbox_agent_mod, "active_sandbox_session", lambda: None)

    cfg = SandboxAgentTarget.normalize_config(
        {"agent_argv": ["sh", "-c", "true"], "tool_mount": str(tools_dir)},
        base_dir=tmp_path,
    )
    target = SandboxAgentTarget(tmp_path, "run-tool-mount", cfg)
    with ExitStack() as stack:
        target._acquire_runtime(stack, "runc")

    assert captured["name"] == "docker"
    assert captured["kwargs"]["tool_mount"] == str(tools_dir.resolve())


@pytest.mark.parametrize("deleted", [True, False])
def test_nonzero_exit_keeps_diagnostics_and_releases_snapshot(tmp_path, monkeypatch, deleted):
    target = SandboxAgentTarget(tmp_path, "test", dict(agent_argv=["runner"], api_key_env="TEST_KEY"))
    monkeypatch.setenv("TEST_KEY", "secret-credential")
    cleanup = AsyncMock(side_effect=None if deleted else RuntimeError("cleanup"))
    backend = SimpleNamespace(delete_snapshot=cleanup)
    monkeypatch.setattr(target, "_acquire_runtime", lambda *_: (backend, None, None, None))
    monkeypatch.setattr(target, "_load_candidate_files", lambda _: {})
    stage = SimpleNamespace(
        exec_result=SimpleNamespace(exit_code=73, stdout="", stderr="SDK error secret-credential", duration_ms=12),
        manifest=SimpleNamespace(snapshot_ref="snapshot"),
        handoff_mode="snapshot",
        cleanup_confirmed=True,
        token_usage={"input_tokens": 42},
        backend_type="docker",
        node_id=None,
        timed_out=False,
        oom_killed=False,
    )
    monkeypatch.setattr(sandbox_agent_mod, "run_sandbox_stage_a", AsyncMock(return_value=stage))
    resources = dict(cpu_cores=1, memory_mb=512, isolation_level="runc")
    workspace = dict(image="image", working_dir="/workspace", resources=resources)
    task = SimpleNamespace(task_id="task", execution_input={"workspace": workspace})
    with pytest.raises(AdapterError if deleted else ExecutionUncertain) as caught:
        target.execute("candidate", task, timeout=10)
    backend.delete_snapshot.assert_awaited_once_with("snapshot")
    assert not (tmp_path / "target-outputs").exists()
    if deleted:
        error = caught.value
        assert not error.retryable and not error.fatal
        assert error.facts["failure_kind"] == "sandbox_exit"
        assert error.facts["token_usage"] == stage.token_usage
        assert error.facts["stage_a"]["exit_code"] == 73
        assert "SDK error" in error.facts["stage_a"]["stderr"]
        assert "secret-credential" not in str(error.facts)


def test_required_files_only_is_opt_in(tmp_path, monkeypatch):
    (tmp_path / "snapshots").mkdir()
    files = {
        "prompts/system.md": SimpleNamespace(content=b"candidate"),
        "agent.yaml": SimpleNamespace(content=b"meta"),
    }
    monkeypatch.setattr(sandbox_agent_mod.SnapshotStore, "load", lambda *_: SimpleNamespace(files=files))
    config = dict(agent_argv=["run"], required_files=["prompts/system.md"])
    target = SandboxAgentTarget(tmp_path, "test", config)
    assert target._load_candidate_files("snapshot").keys() == files.keys()
    target.config["required_files_only"] = True
    assert target._load_candidate_files("snapshot") == {"prompts/system.md": b"candidate"}


@pytest.mark.parametrize("retryable", [True, False])
def test_execute_preserves_token_usage_on_handoff_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    retryable: bool,
) -> None:
    from types import SimpleNamespace

    from corsi.contracts.benchmark import AdapterError
    from corsi.substrate.sandbox.backends.protocol import ExecResult
    from corsi.substrate.sandbox.errors import SandboxHandoffError

    secret = "sk-sandbox-handoff-secret-999"
    usage = {
        "provider": "openai-compatible",
        "model": "demo-model",
        "complete": True,
        "granularity": "aggregate",
        "call_count": 2,
        "usage": {"input_tokens": 120, "output_tokens": 30},
    }

    async def _fake_run_stage_a(*_args: Any, **_kwargs: Any) -> Any:
        raise SandboxHandoffError(
            "Stage A snapshot handoff failed: boom",
            handoff_mode="snapshot",
            token_usage=usage,
            exec_result=ExecResult(
                command_id="cmd-1",
                exit_code=0,
                stdout=f"key={secret}",
                stderr="",
                duration_ms=42,
                peak_memory_bytes=None,
                timed_out=False,
            ),
            cleanup_confirmed=True,
            retryable=retryable,
            backend_type="docker_runc",
            node_id="node-a",
        )

    class _FakeStackBackend:
        def capabilities(self):
            raise AssertionError("not used")

    monkeypatch.setattr(sandbox_agent_mod, "run_sandbox_stage_a", _fake_run_stage_a)
    monkeypatch.setattr(sandbox_agent_mod, "secrets_from", lambda: (secret,))
    monkeypatch.setattr(
        SandboxAgentTarget,
        "_acquire_runtime",
        lambda self, stack, level: (_FakeStackBackend(), None, None, None),
    )
    monkeypatch.setattr(SandboxAgentTarget, "_load_candidate_files", lambda self, snapshot_id: {})
    monkeypatch.setattr(SandboxAgentTarget, "_load_public_bundle", lambda self, workspace: {})

    cfg = SandboxAgentTarget.normalize_config({"agent_argv": ["sh", "-c", "true"]}, base_dir=tmp_path)
    target = SandboxAgentTarget(tmp_path, "run-handoff", cfg)
    task = SimpleNamespace(
        task_id="t-1",
        content_id="c-1",
        repetition=0,
        public_input={"prompt": "hi"},
        execution_input={
            "workspace": {
                "image": "python:3.11-slim",
                "working_dir": "/workspace",
                "resources": {"cpu_cores": 1, "memory_mb": 256, "isolation_level": "runc"},
            }
        },
    )

    with pytest.raises(AdapterError) as exc_info:
        target.execute("snap-1", task, timeout=30.0)

    err = exc_info.value
    assert err.retryable is retryable
    assert err.fatal is (not retryable)
    assert err.facts["failure_kind"] == "handoff_failed"
    assert err.facts["token_usage"] == usage
    assert err.facts["stage_a"]["handoff_mode"] == "snapshot"
    assert err.facts["stage_a"]["cleanup_confirmed"] is True
    assert secret not in err.facts["stage_a"]["stdout"]
