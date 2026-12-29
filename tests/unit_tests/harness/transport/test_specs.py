# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for build_acp_spawn_spec across all 6 built-in harnesses."""

from __future__ import annotations

import json

import pytest

from corsi.harness.transport.specs import build_acp_spawn_spec


@pytest.mark.unit
@pytest.mark.parametrize(  # test-lint: allow-large-table (all built-in ACP backends and aliases)
    ("backend", "expected_command"),
    [
        ("liteagent", ("corsi", "liteagent-acp")),
        ("liteagent-source", ("corsi", "liteagent-acp")),
        ("codex", ("codex-acp",)),
        ("codex-source", ("codex-acp",)),
        ("claude", ("claude-agent-acp",)),
        ("claude-code", ("claude-agent-acp",)),
        ("dsh", ("dsh", "--profile", "acp")),
        ("dsh-v2", ("dsh", "--profile", "acp")),
        ("pi", ("pi-acp",)),
        ("pi-agent", ("pi-acp",)),
        ("jiuwenswarm", ("jiuwenswarm-acp",)),
        ("jiuwenswarm-source", ("jiuwenswarm-acp",)),
        ("custom-agent", ("custom-agent-acp",)),
    ],
)
def test_build_acp_spawn_spec_all_backends(tmp_path, backend, expected_command):
    home = tmp_path / f"home-{backend}"
    spec = build_acp_spawn_spec(backend, home_dir=home)

    assert spec.command == expected_command
    assert spec.cwd == home.resolve()
    assert spec.env["HOME"] == str(home.resolve())
    assert home.is_dir()


@pytest.mark.unit
def test_build_acp_spawn_spec_always_guarantees_home(tmp_path):
    home = tmp_path / "isolated-home"
    spec_without_env = build_acp_spawn_spec("jiuwenswarm", home_dir=home)
    assert spec_without_env.env["HOME"] == str(home.resolve())

    spec_with_override = build_acp_spawn_spec(
        "jiuwenswarm",
        home_dir=home,
        model_env={"HOME": "", "OPENAI_API_KEY": "k-test"},
    )
    assert spec_with_override.env["HOME"] == str(home.resolve())
    assert spec_with_override.env["OPENAI_API_KEY"] == "k-test"

    spec_with_other_home = build_acp_spawn_spec(
        "pi",
        home_dir=home,
        model_env={"HOME": "/should/not/leak"},
    )
    assert spec_with_other_home.env["HOME"] == str(home.resolve())


@pytest.mark.unit
def test_build_acp_spawn_spec_jiuwenswarm_gateway_url_and_override(tmp_path):
    home = tmp_path / "js-home"
    url = "ws://127.0.0.1:43210/acp"
    spec = build_acp_spawn_spec("jiuwenswarm", home_dir=home, gateway_url=url)
    assert spec.command == ("jiuwenswarm-acp", "--gateway-url", url)

    overridden = build_acp_spawn_spec(
        "jiuwenswarm",
        home_dir=home,
        gateway_url=url,
        adapter_command=("custom-js-acp", "--flag"),
    )
    assert overridden.command == ("custom-js-acp", "--flag")

    # Non-jiuwenswarm backends ignore gateway_url in default command.
    dsh_spec = build_acp_spawn_spec("dsh", home_dir=home, gateway_url=url)
    assert dsh_spec.command == ("dsh", "--profile", "acp")


@pytest.mark.unit
def test_build_acp_spawn_spec_backend_config_files(tmp_path):
    codex_home = tmp_path / "codex-home"
    build_acp_spawn_spec("codex", home_dir=codex_home)
    codex_cfg = (codex_home / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert 'sandbox_mode = "danger-full-access"' in codex_cfg

    claude_home = tmp_path / "claude-home"
    claude_spec = build_acp_spawn_spec(
        "claude",
        home_dir=claude_home,
        model_env={
            "OPENAI_API_KEY": "k-1",
            "OPENAI_BASE_URL": "http://127.0.0.1:8080/v1/",
            "OPENAI_MODEL": "m-1",
        },
    )
    settings = json.loads((claude_home / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert settings == {"disableNonessentialTraffic": True}
    assert claude_spec.env["CLAUDE_CONFIG_DIR"] == str((claude_home / ".claude").resolve())
    assert claude_spec.env["ANTHROPIC_API_KEY"] == "k-1"
    assert claude_spec.env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:8080"
    assert claude_spec.env["ANTHROPIC_MODEL"] == "m-1"


@pytest.mark.unit
def test_build_acp_spawn_spec_candidate_binary_fail_closed(tmp_path):
    home = tmp_path / "bin-home"
    with pytest.raises(FileNotFoundError, match="refusing PATH fallback"):
        build_acp_spawn_spec("codex", home_dir=home, candidate_binary=tmp_path / "missing-bin")

    non_exec = tmp_path / "bin" / "codex"
    non_exec.parent.mkdir(parents=True)
    non_exec.write_text("#!/bin/sh\n", encoding="utf-8")
    with pytest.raises(FileNotFoundError, match="not executable"):
        build_acp_spawn_spec("codex", home_dir=home, candidate_binary=non_exec)

    non_exec.chmod(0o755)
    spec = build_acp_spawn_spec("codex", home_dir=home, candidate_binary=non_exec)
    assert spec.env["CORSI_CANDIDATE_BINARY"] == str(non_exec.resolve())
    assert spec.env["PATH"].startswith(str(non_exec.parent.resolve()))
