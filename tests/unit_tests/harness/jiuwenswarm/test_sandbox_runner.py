# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""sandbox inputs and the Process CLI result contract; image build probes the real SDK."""

import json
from types import SimpleNamespace

import pytest

from corsi.harness.jiuwenswarm import sandbox_runner
from corsi.harness.jiuwenswarm.runtime.run_agent import _replace_workspace_system
from corsi.harness.jiuwenswarm.sandbox import target_options


@pytest.mark.parametrize("candidate", ["sandbox-A", "sandbox-B"])
def test_sandbox_candidate_replaces_native_system_without_changing_task(tmp_path, candidate):
    prompt = tmp_path / "prompts/system.md"
    prompt.parent.mkdir()
    (tmp_path / "instruction.md").write_text("edit workbook", encoding="utf-8")
    prompt.write_text(candidate, encoding="utf-8")
    request = sandbox_runner._request(tmp_path)
    assert request["mode"] == "agent.code.normal"
    assert request["workspace"]["trusted_dirs"] == [str(tmp_path)]
    messages = [dict(role="system", content="native"), dict(role="user", content=request["input"])]
    _replace_workspace_system(messages, request["system_prompt"])
    assert messages == [dict(role="system", content=candidate), dict(role="user", content="edit workbook")]


@pytest.mark.parametrize("name", ["prompts/system.md", "instruction.md"])
def test_missing_or_blank_input_never_runs(tmp_path, name):
    (tmp_path / "prompts").mkdir()
    for item in ("prompts/system.md", "instruction.md"):
        if item != name:
            (tmp_path / item).write_text("supplied", encoding="utf-8")
    with pytest.raises(FileNotFoundError):
        sandbox_runner.main(tmp_path)
    (tmp_path / name).write_text("  ", encoding="utf-8")
    with pytest.raises(ValueError, match="Empty sandbox input"):
        sandbox_runner.main(tmp_path)


@pytest.mark.parametrize(
    "change", [dict(status="failed"), dict(exit_code=5), dict(error="failure"), dict(request_id="stale")]
)
def test_sandbox_requires_one_correlated_success(change):
    result = dict(type="result", schema_version="0.1", request_id="run", status="completed", exit_code=0)
    success = json.dumps(result)
    sandbox_runner._check_result([success], "run")
    with pytest.raises(RuntimeError):
        sandbox_runner._check_result([json.dumps(result | change)], "run")


@pytest.mark.parametrize("count", [0, 2])
def test_sandbox_rejects_missing_or_duplicate_result(count):
    success = json.dumps(dict(type="result", schema_version="0.1", request_id="run", status="completed", exit_code=0))
    with pytest.raises(RuntimeError):
        sandbox_runner._check_result([success] * count, "run")


def test_nonzero_exit_redacts_gateway_and_keeps_workspace_clean(tmp_path, monkeypatch, caplog):
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts/system.md").write_text("candidate")
    (tmp_path / "instruction.md").write_text("task")
    env = dict(OPENAI_API_KEY="lease-key", OPENAI_BASE_URL="http://gateway.invalid")
    monkeypatch.setattr(sandbox_runner, "_environment", lambda home: env)

    def fail(command, *, stdout, stderr, cwd, **kwargs):
        assert not cwd.is_relative_to(tmp_path)
        stdout.write(b"private events")
        stderr.write(b"x" * 5000 + b"SDK failed: lease-key http://gateway.invalid")
        return SimpleNamespace(returncode=73)

    monkeypatch.setattr(sandbox_runner.subprocess, "run", fail)
    monkeypatch.chdir(tmp_path)
    assert sandbox_runner.main() == 73
    diagnostic = caplog.text
    assert "SDK failed" in diagnostic and len(diagnostic) < 4000
    assert all(value not in diagnostic for value in (*env.values(), "private events"))
    assert sorted(path.name for path in tmp_path.iterdir()) == ["instruction.md", "prompts"]


def test_sandbox_command_and_model_only_gateway_defaults():
    options = target_options({"max_calls": 8})
    assert options["agent_argv"] == ["/opt/jiuwenswarm/run-sandbox"]
    assert options["timeout"] == 600
    assert options["candidate_network_mode"] == "egress-gateway"
    assert options["allowed_domains"] == []
    custom = target_options(dict(max_calls=8, timeout=30, agent_argv=["/custom", "--task"]))
    assert custom["agent_argv"] == ["/custom", "--task"] and custom["timeout"] == 30
    with pytest.raises(ValueError, match="candidate_network_mode"):
        target_options(dict(max_calls=8, candidate_network_mode="no-network"))
