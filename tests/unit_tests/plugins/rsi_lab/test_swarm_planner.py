# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline unit tests for the isolated JiuwenSwarm planning adapter."""

from __future__ import annotations

import importlib
import importlib.util
import io
import json
import os
import subprocess
import tempfile
from pathlib import Path

import pytest
import yaml

from apps.rsi_lab import swarm_planner

requires_swarm = pytest.mark.skipif(not swarm_planner.available(), reason="Optional JiuwenSwarm SDK not installed")


class _RecordingStdin(io.StringIO):
    def __init__(self) -> None:
        super().__init__()
        self.written = ""

    def close(self) -> None:
        self.written = self.getvalue()
        super().close()


class _FakePopen:
    """Minimal offline Popen stand-in capturing spawn args, env, and stdin."""

    def __init__(self, stdout_lines: list[str], *, returncode: int = 0, stderr_text: str = "") -> None:
        self._stdout_lines = stdout_lines
        self._returncode = returncode
        self._stderr_text = stderr_text
        self.calls: list[dict[str, object]] = []
        self.stdin = _RecordingStdin()
        self.stdout = io.StringIO("".join(stdout_lines))
        self.stderr = io.StringIO(stderr_text)
        self.terminated = False
        self.killed = False

    def __call__(self, argv, **kwargs):
        config = Path(kwargs["env"]["JIUWENSWARM_CONFIG_DIR"]) / "config.yaml"
        self.calls.append({"argv": argv, "kwargs": kwargs, "config": config.read_text(encoding="utf-8")})
        return self

    def poll(self):
        return self._returncode if self.stdout.closed or self.stdout.tell() > 0 else None

    def wait(self, timeout=None):
        return self._returncode

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


@requires_swarm
def test_available_matches_real_sdk_and_rejects_missing_dependency(monkeypatch):
    assert swarm_planner.available() is True

    real_find_spec = importlib.util.find_spec

    def missing_machine(name, package=None):
        if name == "jiuwenswarm.channels.process_cli.machine_entry":
            return None
        return real_find_spec(name, package)

    monkeypatch.setattr(importlib.util, "find_spec", missing_machine)
    assert swarm_planner.available() is False


def test_available_returns_false_on_incompatible_protocol(monkeypatch):
    real_import = importlib.import_module

    class _BrokenProtocol:
        SingleAgentMode = object()

    def broken_import(name, package=None):
        if name == "jiuwenswarm.channels.process_cli.protocol":
            return _BrokenProtocol
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", broken_import)
    assert swarm_planner.available() is False


def test_plan_fails_closed_when_sdk_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(swarm_planner, "available", lambda: False)
    with pytest.raises(RuntimeError, match="不可用"):
        swarm_planner.plan(
            workspace=tmp_path,
            prompt="plan",
            model="demo-model",
            base_url="http://127.0.0.1:8000/v1",
            api_key="dummy-key",
            progress=lambda _: None,
        )


@pytest.mark.parametrize(
    ("kwargs", "exc_type"),
    [
        ({"prompt": "   "}, ValueError),
        ({"model": "bad\nmodel"}, ValueError),
        ({"base_url": "ftp://127.0.0.1/v1"}, ValueError),
        ({"base_url": "http://user:pass@127.0.0.1:8000/v1"}, ValueError),
        ({"base_url": "http://127.0.0.1:8000/v1?x=1"}, ValueError),
        ({"api_key": "line1\nline2"}, ValueError),
        ({"api_key": ""}, ValueError),
        ({"timeout_seconds": 0}, ValueError),
        ({"timeout_seconds": True}, TypeError),
    ],
)
def test_plan_validates_inputs_before_spawning(tmp_path, monkeypatch, kwargs, exc_type):
    monkeypatch.setattr(swarm_planner, "available", lambda: True)

    def fail_spawn(*args, **kwargs):
        raise AssertionError("subprocess must not spawn on invalid inputs")

    monkeypatch.setattr(subprocess, "Popen", fail_spawn)
    params = {
        "workspace": tmp_path,
        "prompt": "请规划一个实验",
        "model": "demo-model",
        "base_url": "http://127.0.0.1:8000/v1",
        "api_key": "dummy-key",
        "progress": lambda _: None,
    }
    params.update(kwargs)
    with pytest.raises(exc_type):
        swarm_planner.plan(**params)


@requires_swarm
def test_plan_isolates_session_disables_tools_and_streams_progress(tmp_path, monkeypatch):
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", "/ambient/data")
    monkeypatch.setenv("JIUWENSWARM_CONFIG_DIR", "/ambient/config")
    monkeypatch.setenv("OPENJIUWEN_RUNTIME_LOG_DIR", "/ambient/logs")
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-secret-must-not-leak")
    monkeypatch.setenv("API_KEY", "ambient-api-key")

    expected_json = json.dumps({"base": "examples/searchqa_harness/searchqa.yaml", "max_attempts": 1})
    stdout_lines = [
        json.dumps({"type": "event", "event_type": "run.started", "payload": {"event_type": "run.started"}}) + "\n",
        json.dumps(
            {"type": "event", "event_type": "chat.llm_call_start", "payload": {"event_type": "chat.llm_call_start"}}
        )
        + "\n",
        json.dumps(
            {
                "type": "event",
                "event_type": "chat.final",
                "payload": {"event_type": "chat.final", "text": expected_json},
            }
        )
        + "\n",
        json.dumps({"type": "result", "status": "completed", "exit_code": 0, "output": expected_json, "error": None})
        + "\n",
    ]
    fake_popen = _FakePopen(stdout_lines)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    events: list[str] = []
    secret = "sk-unit-test-secret-value"
    answer = swarm_planner.plan(
        workspace=tmp_path,
        prompt="请规划 SearchQA 实验",
        model="demo-model",
        base_url="http://127.0.0.1:9999/v1",
        api_key=secret,
        progress=events.append,
    )

    assert answer == expected_json
    assert any("初始化隔离规划环境" in msg for msg in events)
    assert any("正在调用模型规划" in msg for msg in events)
    assert len(fake_popen.calls) == 1

    call = fake_popen.calls[0]
    argv = call["argv"]
    kwargs = call["kwargs"]
    assert isinstance(argv, list)
    assert kwargs.get("shell", False) is False
    assert Path(argv[2]).resolve() == Path(swarm_planner.__file__).resolve()

    env = kwargs["env"]
    runtime_dir = Path(kwargs["cwd"]).resolve()
    if os.name == "nt":
        assert runtime_dir.is_relative_to(Path(tempfile.gettempdir()).resolve())
        assert not runtime_dir.exists()
    else:
        assert runtime_dir.is_relative_to(tmp_path.resolve() / ".jiuwenswarm")
    assert Path(env["JIUWENSWARM_DATA_DIR"]).resolve().is_relative_to(runtime_dir)
    assert Path(env["JIUWENSWARM_CONFIG_DIR"]).resolve().is_relative_to(runtime_dir)
    assert Path(env["JIUWENSWARM_HOME"]).resolve() == runtime_dir
    assert Path(env["OPENJIUWEN_RUNTIME_LOG_DIR"]).resolve().is_relative_to(runtime_dir)
    assert "OPENAI_API_KEY" not in env
    assert "API_KEY" not in env
    assert env["PYTHONSAFEPATH"] == "1"
    assert env["CORSI_SWARM_API_KEY"] == secret

    config_raw = call["config"]
    assert secret not in config_raw
    cfg = yaml.safe_load(config_raw)
    assert cfg["rsi"]["enabled"] is False
    assert cfg["symphony"]["enabled"] is False
    assert cfg["memory"]["engine"] == "none"
    assert cfg["task_memory"]["enabled"] is False
    assert cfg["hooks"]["disable_all_hooks"] is True
    assert cfg["mcp"]["servers"] == []
    assert cfg["tools"] == []
    assert cfg["react"]["subagent_runtime"]["enabled"] is False
    assert cfg["permissions"]["defaults"] == {"*": "deny"}
    for dangerous in ("bash", "powershell", "mcp_exec_command", "create_terminal", "write_file", "edit_file"):
        assert cfg["permissions"]["tools"][dangerous] == "deny"

    sent = json.loads(fake_popen.stdin.written)
    protocol = importlib.import_module("jiuwenswarm.channels.process_cli.protocol")
    parsed_run = protocol.OneShotRunInput.from_dict(sent)
    assert parsed_run.mode == "agent.code.normal"
    assert parsed_run.agent is not None
    assert parsed_run.agent.tools == ()
    assert parsed_run.skills == ()
    assert parsed_run.mcp == ()
    assert parsed_run.max_turns == 1
    assert Path(parsed_run.workspace.cwd).resolve().is_relative_to(runtime_dir)
    assert parsed_run.permissions["tools"]["bash"] == "deny"
    assert parsed_run.permissions["tools"]["write_file"] == "deny"


@requires_swarm
def test_plan_redacts_api_key_from_failure_diagnostics(tmp_path, monkeypatch):
    secret = "sk-sensitive-token-999"
    stdout_lines = [
        json.dumps(
            {
                "type": "result",
                "status": "failed",
                "exit_code": 1,
                "output": None,
                "error": {"code": "AUTH_ERR", "message": f"bad key {secret}"},
            }
        )
        + "\n"
    ]
    fake_popen = _FakePopen(stdout_lines, returncode=1)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    with pytest.raises(RuntimeError) as exc_info:
        swarm_planner.plan(
            workspace=tmp_path,
            prompt="plan",
            model="demo-model",
            base_url="http://127.0.0.1:9999/v1",
            api_key=secret,
            progress=lambda _: None,
        )
    assert secret not in str(exc_info.value)
    assert "***" in str(exc_info.value)


@requires_swarm
def test_plan_handles_missing_terminal_result_and_timeout(tmp_path, monkeypatch):
    secret = "sk-stderr-secret-123"
    fake_missing = _FakePopen([], returncode=1, stderr_text=f"fatal with {secret}")
    monkeypatch.setattr(subprocess, "Popen", fake_missing)
    with pytest.raises(RuntimeError) as exc_info:
        swarm_planner.plan(
            workspace=tmp_path,
            prompt="plan",
            model="demo-model",
            base_url="http://127.0.0.1:9999/v1",
            api_key=secret,
            progress=lambda _: None,
        )
    assert secret not in str(exc_info.value)

    class _TimeoutPopen(_FakePopen):
        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired(cmd=["python"], timeout=timeout or 1)

    fake_timeout = _TimeoutPopen([])
    monkeypatch.setattr(subprocess, "Popen", fake_timeout)
    with pytest.raises(TimeoutError, match="超时"):
        swarm_planner.plan(
            workspace=tmp_path,
            prompt="plan",
            model="demo-model",
            base_url="http://127.0.0.1:9999/v1",
            api_key=secret,
            progress=lambda _: None,
            timeout_seconds=1.0,
        )
    assert fake_timeout.terminated or fake_timeout.killed


@requires_swarm
def test_plan_falls_back_to_delta_stream_and_integrates_with_rsi_lab(tmp_path, monkeypatch):
    from apps.rsi_lab import agent_service, planner

    runtimes = {row["id"]: row for row in agent_service.planners(None)["runtimes"]}
    assert runtimes["jiuwenswarm"]["available"] is True

    catalog = {
        "templates": [{"path": "examples/searchqa_harness/searchqa.yaml", "benchmark": "searchqa"}],
        "methods": [],
    }
    (tmp_path / "catalog.json").write_text(json.dumps(catalog), encoding="utf-8")
    skill_dir = tmp_path / ".agents" / "skills" / "corsi-experiment"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("# Skill\nUse registered template.", encoding="utf-8")

    stdout_lines = [
        json.dumps({"type": "event", "event_type": "chat.delta", "payload": {"delta": '{"base":"examples/'}}) + "\n",
        json.dumps(
            {
                "type": "event",
                "event_type": "chat.delta",
                "payload": {"delta": 'searchqa_harness/searchqa.yaml","max_attempts":1}'},
            }
        )
        + "\n",
        json.dumps({"type": "result", "status": "completed", "exit_code": 0, "output": None, "error": None}) + "\n",
    ]
    fake_popen = _FakePopen(stdout_lines)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    progress_items: list[str] = []
    answer = planner.generate(
        tmp_path,
        "jiuwenswarm",
        "跑一轮 SearchQA",
        {"model": "demo-model", "base_url": "http://127.0.0.1:9999/v1", "api_key": "dummy-key"},
        progress_items.append,
    )
    assert json.loads(answer) == {"base": "examples/searchqa_harness/searchqa.yaml", "max_attempts": 1}
    assert any("corsi-experiment" in item for item in progress_items)


@requires_swarm
def test_swarm_plan_emits_redacted_streaming_events(tmp_path, monkeypatch):
    secret = "sk-stream-secret-xyz"
    stdout_lines = [
        json.dumps({"type": "event", "event_type": "run.started", "payload": {"event_type": "run.started"}}) + "\n",
        json.dumps(
            {"type": "event", "event_type": "chat.llm_call_start", "payload": {"event_type": "chat.llm_call_start"}}
        )
        + "\n",
        json.dumps(
            {
                "type": "event",
                "event_type": "chat.reasoning_delta",
                "payload": {"delta": f"思考中（隐藏 {secret}）"},
            }
        )
        + "\n",
        json.dumps(
            {"type": "event", "event_type": "chat.delta", "payload": {"delta": "先选用 SearchQA 模板。\n"}}
        )
        + "\n",
        json.dumps(
            {
                "type": "event",
                "event_type": "chat.delta",
                "payload": {"delta": '```json\n{"base":"examples/searchqa_harness/searchqa.yaml","max_attempts":1}\n```'},
            }
        )
        + "\n",
        json.dumps({"type": "result", "status": "completed", "exit_code": 0, "output": None, "error": None}) + "\n",
    ]
    fake_popen = _FakePopen(stdout_lines)
    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    stream_events: list[dict] = []
    answer = swarm_planner.plan(
        workspace=tmp_path,
        prompt="规划 SearchQA",
        model="demo-model",
        base_url="http://127.0.0.1:9999/v1",
        api_key=secret,
        progress=lambda _: None,
        on_event=stream_events.append,
    )
    assert "先选用 SearchQA 模板" in answer
    assert any(ev.get("type") == "reasoning" and "***" in ev.get("delta", "") for ev in stream_events)
    assert not any(secret in json.dumps(ev, ensure_ascii=False) for ev in stream_events)
    assert any(ev.get("type") == "text" and "SearchQA" in ev.get("delta", "") for ev in stream_events)
    assert any(ev.get("type") == "step" and ev.get("id") == "swarm-llm" and ev.get("status") == "done" for ev in stream_events)
