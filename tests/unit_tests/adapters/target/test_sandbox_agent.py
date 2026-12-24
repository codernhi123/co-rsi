# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for SandboxAgentTarget configuration and tool_mount wiring."""

from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
from typing import Any

import pytest

from corsi.adapters.target import sandbox_agent as sandbox_agent_mod
from corsi.adapters.target.sandbox_agent import SandboxAgentTarget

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
