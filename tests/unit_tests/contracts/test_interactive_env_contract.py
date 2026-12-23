# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Contracts for interactive_env execution specs, tool bridges and LocalTarget hosting."""

import json
from pathlib import Path

import pytest

from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.adapters.target.local import LocalTarget
from corsi.contracts.benchmark import AdapterError, Task, execution_spec, validate_execution_input
from corsi.contracts.environment import (
    EnvironmentChannelError,
    EnvironmentHandle,
    InteractiveEnvironment,
    ToolCallEndpoint,
    validate_tool_schemas,
)
from corsi.harness.liteagent.runner import LiteAgentAdapter
from corsi.harness.liteagent.runtime.env_tools import attach_liteagent_tools
from corsi.kernel.evaluation.evaluator import _execution_result
from corsi.substrate.metering.external_usage import UsageStats
from corsi.substrate.process.supervision import ExecutionUncertain
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore


def test_execution_spec_validates_interactive_env_pairing():
    spec = execution_spec(
        {
            "workspace": {
                "kind": "interactive_env",
                "provider": "pkg.mod:Env",
                "config": {"k": 1},
            },
            "result": {"kind": "env_artifacts", "artifact_name": "env_state"},
        }
    )
    assert spec["workspace"]["provider"] == "pkg.mod:Env"
    assert spec["result"]["artifact_name"] == "env_state"
    assert validate_execution_input(spec, {"environment": {"id": 1}}) == {"id": 1}

    for bad_input in (None, {}, {"environment": "nope"}, {"workspace": {}}):
        with pytest.raises(ValueError):
            validate_execution_input(spec, bad_input)

    for bad_conditions in (
        {"workspace": {"kind": "interactive_env", "provider": "pkg.mod:Env"}},
        {"result": {"kind": "env_artifacts", "artifact_name": "env_state"}},
        {"workspace": {"kind": "interactive_env", "provider": "no_colon"}, "result": {"kind": "env_artifacts", "artifact_name": "a"}},
        {"workspace": {"kind": "interactive_env", "provider": "a:B"}, "result": {"kind": "env_artifacts", "artifact_name": "../bad"}},
        {"workspace": {"kind": "git"}, "result": {"kind": "env_artifacts", "artifact_name": "a"}},
    ):
        with pytest.raises(ValueError):
            execution_spec(bad_conditions)


def test_tool_schema_and_endpoint_validation():
    schema = {
        "name": "do_step",
        "description": "Perform one step.",
        "parameters": {"type": "object", "properties": {"cmd": {"type": "string"}}},
    }
    assert validate_tool_schemas([schema]) == (schema,)
    for invalid in ([], [{}], [schema, schema], [dict(schema, name="1bad")], [dict(schema, parameters={"type": "string"})]):
        with pytest.raises(ValueError):
            validate_tool_schemas(invalid)
    with pytest.raises(ValueError, match="loopback"):
        ToolCallEndpoint(url="https://example.invalid/call", token="t", timeout=5.0, tools=(schema,))


def test_attach_liteagent_tools_registers_without_overwriting_reserved():
    registered = {}

    class Bundle:
        def register_tool(self, schema, call, *, delegable=True, extension=True):
            assert extension is True
            registered[schema["name"]] = (schema, call, delegable)

    attach_liteagent_tools(
        Bundle(),
        {
            "url": "http://127.0.0.1:9999/call",
            "token": "secret",
            "timeout": 5.0,
            "tools": [
                {
                    "name": "env_action",
                    "description": "Run action",
                    "parameters": {"type": "object", "properties": {}},
                }
            ],
        },
    )
    assert "env_action" in registered


def _make_snapshot(run_dir: Path):
    source = run_dir / "candidate"
    (source / "prompts").mkdir(parents=True, exist_ok=True)
    (source / "prompts/system.md").write_text("system", encoding="utf-8")
    store = SnapshotStore(run_dir, FileRules(lambda _: True, "test"))
    return store.capture(source, ["prompts/system.md"])


class _FakeEnv(InteractiveEnvironment):
    behavior = "success"
    events = []
    last_token = None

    @classmethod
    def from_execution(cls, config, *, directory, run_id):
        return cls(directory=Path(directory), run_id=run_id)

    def __init__(self, *, directory, run_id):
        self.directory = directory
        self.run_id = run_id

    async def start(self, task, env_input, *, snapshot_id, working_dir, deadline):
        type(self).events.append("start")
        type(self).last_token = "exec-secret-token"
        if type(self).behavior == "start_fail":
            raise RuntimeError("boom")
        return EnvironmentHandle(
            endpoint=ToolCallEndpoint(
                url="http://127.0.0.1:12345/call",
                token=type(self).last_token,
                timeout=5.0,
                tools=(
                    {
                        "name": "fake_step",
                        "description": "Step",
                        "parameters": {"type": "object", "properties": {}},
                    },
                ),
            ),
            prompt_addon="ENV-ADDON",
        )

    async def finish(self, task, *, snapshot_id, archive_dir, deadline):
        type(self).events.append("finish")
        if type(self).behavior == "finish_fail":
            raise RuntimeError("finish boom")
        archive = Archive(Path(archive_dir) / "target-outputs", self.run_id)
        ref = archive.write_artifact("state.json", encode({"ok": True, "task_id": task.task_id}))
        return dict(ref, path="target-outputs/" + ref["path"])

    async def close(self):
        type(self).events.append("close")
        if type(self).behavior == "close_uncertain":
            raise ExecutionUncertain("cleanup unconfirmed")


@pytest.mark.parametrize("behavior", ["success", "start_fail", "finish_fail", "close_uncertain"])
def test_local_target_hosts_interactive_env_lifecycle(tmp_path, monkeypatch, behavior):
    _FakeEnv.behavior = behavior
    _FakeEnv.events = []
    _FakeEnv.last_token = None
    for key, value in {
        "OPENAI_API_KEY": "test-api-key",
        "OPENAI_BASE_URL": "https://example.invalid/v1",
        "MODEL_NAME": "m",
    }.items():
        monkeypatch.setenv(key, value)

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    snapshot = _make_snapshot(run_dir)
    conditions = {
        "workspace": {
            "kind": "interactive_env",
            "provider": f"{__name__}:_FakeEnv",
            "config": {},
        },
        "result": {"kind": "env_artifacts", "artifact_name": "fake_state"},
    }
    target = LocalTarget.from_runtime(
        dict(backend="liteagent", max_turns=3, timeout=30, max_tokens=128),
        dict(directory=run_dir, run_id="run", conditions=conditions),
    )
    task = Task("t1", digest(b"t1"), "train", {"prompt": "Solve"}, execution_input={"environment": {"seed": 1}})
    usage = UsageStats(prompt_tokens=3, completion_tokens=2, total_tokens=5, llm_calls=1)

    async def fake_arun(self, materialized_dir, task_prompt, working_dir, ctx=None):
        assert "ENV-ADDON" in task_prompt
        assert ctx["allow_no_final_text"] is True
        assert ctx["runtime_tools"]["token"] == "exec-secret-token"
        assert "control_token" not in ctx["runtime_tools"]
        return "", [], usage, None

    monkeypatch.setattr(LiteAgentAdapter, "arun_task", fake_arun)

    if behavior == "close_uncertain":
        with pytest.raises(ExecutionUncertain):
            target.execute(snapshot.snapshot_id, task, timeout=30)
        assert _FakeEnv.events == ["start", "finish", "close"]
        return

    if behavior == "success":
        result = target.execute(snapshot.snapshot_id, task, timeout=30)
        assert _FakeEnv.events == ["start", "finish", "close"]
        assert "answer" not in result
        assert "fake_state" in result["result_artifacts"]
        scoring = _execution_result(result, task, snapshot.snapshot_id, target, spec=execution_spec(conditions))
        assert "answer" not in scoring
        assert scoring["result_artifacts"]["fake_state"] == result["result_artifacts"]["fake_state"]
        assert json.loads((run_dir / result["result_artifacts"]["fake_state"]["path"]).read_bytes()) == {
            "ok": True,
            "task_id": "t1",
        }
        assert "exec-secret-token" not in json.dumps(result["output"])
        return

    with pytest.raises(AdapterError) as exc_info:
        target.execute(snapshot.snapshot_id, task, timeout=30)
    assert exc_info.value.fatal is True
    assert exc_info.value.facts["output"]["failure_kind"] == "configuration"
    assert exc_info.value.facts["output"]["error"].startswith("EnvironmentInfrastructureError:")
    if behavior == "finish_fail":
        assert _FakeEnv.events == ["start", "finish", "close"]
        assert exc_info.value.facts["token_usage"]["usage"] == dict(input_tokens=3, output_tokens=2)
    else:
        assert _FakeEnv.events == ["start", "close"]


def test_local_target_rejects_interactive_env_in_container():
    conditions = {
        "workspace": {"kind": "interactive_env", "provider": f"{__name__}:_FakeEnv", "config": {}},
        "result": {"kind": "env_artifacts", "artifact_name": "fake_state"},
    }
    with pytest.raises(ValueError, match="host execution"):
        LocalTarget.validate_execution_spec(
            dict(backend="liteagent", container_image="img:latest"),
            execution_spec(conditions),
        )


def test_retired_interactive_harness_names_give_migration_error():
    from corsi.harness.registry import harness

    for name in ("alfworld", "appworld"):
        with pytest.raises(ValueError, match="interactive_env"):
            harness(name)


def test_env_tools_raises_channel_error_on_500_and_connection_failure(monkeypatch):
    import asyncio

    import httpx

    registered = {}

    class Bundle:
        def register_tool(self, schema, call, *, delegable=True, extension=True):
            registered[schema["name"]] = call

    attach_liteagent_tools(
        Bundle(),
        {
            "url": "http://127.0.0.1:9999/call",
            "token": "secret",
            "timeout": 5.0,
            "tools": [{"name": "step", "description": "Step", "parameters": {"type": "object", "properties": {}}}],
        },
    )

    class Fail500Client:
        def __init__(self, **kwargs):
            assert kwargs["trust_env"] is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, *args, **kwargs):
            return httpx.Response(500, json={"error": "boom"})

    monkeypatch.setattr(httpx, "AsyncClient", Fail500Client)
    with pytest.raises(EnvironmentChannelError, match="500"):
        asyncio.run(registered["step"]({}, None))

    class DisconnectClient(Fail500Client):
        async def post(self, *args, **kwargs):
            raise httpx.ConnectError("closed")

    monkeypatch.setattr(httpx, "AsyncClient", DisconnectClient)
    with pytest.raises(EnvironmentChannelError, match="unavailable"):
        asyncio.run(registered["step"]({}, None))


def test_liteagent_distinguishes_early_empty_stop_from_max_turns(tmp_path):
    import asyncio
    from types import SimpleNamespace

    from corsi.harness.liteagent.resources.runtime.agent import LiteAgent, TurnBudget
    from corsi.harness.liteagent.resources.runtime.rail_base import AgentCard, AssistantResponse
    from corsi.harness.liteagent.resources.runtime.workspace import WorkspaceBundle

    def run_turns(max_turns):
        calls = 0

        async def empty_model(_messages, *, tools=None):
            nonlocal calls
            calls += 1
            return AssistantResponse(content="")

        class DummyCallbacks:
            inputs = None

            async def fire(self, _event):
                pass

            def consume_force_finish(self):
                return None

        class DummyTrace:
            def event(self, *_args, **_kwargs):
                pass

        ctx = SimpleNamespace(
            turn=0,
            max_turns=max_turns,
            budget=TurnBudget(max_turns),
            workspace=WorkspaceBundle(tmp_path, "sys"),
            trace=DummyTrace(),
            identity={},
            role_calls={},
            agent_id="liteagent",
            model_call=empty_model,
            state={},
        )
        agent = LiteAgent(AgentCard(id="liteagent", name="liteagent"))
        return asyncio.run(agent._turns(ctx, [{"role": "user", "content": "hi"}], DummyCallbacks()))

    assert run_turns(5) == ("", "llm_error: model returned no final answer text")
    assert run_turns(1) == ("", "max_turns_reached")


def test_zero_call_candidate_traceback_is_execution_failure():
    from corsi.adapters.target.agent import classify_failure

    assert (
        classify_failure(
            'RuntimeError: LiteAgent process failed: ... File "/candidate/rails/bad.py", line 1\nNameError',
            [],
        )
        == "execution"
    )
    assert classify_failure("RuntimeError: LiteAgent process failed: bwrap: fail", []) == "configuration"
    assert (
        classify_failure(
            'EnvironmentInfrastructureError: ... File "/candidate/rails/bad.py", line 1\nNameError',
            [],
        )
        == "configuration"
    )


def test_local_target_classifies_interactive_transport_failure_as_transient(tmp_path, monkeypatch):
    _FakeEnv.behavior = "success"
    _FakeEnv.events = []
    _FakeEnv.last_token = None
    for key, value in {
        "OPENAI_API_KEY": "test-api-key",
        "OPENAI_BASE_URL": "https://example.invalid/v1",
        "MODEL_NAME": "m",
    }.items():
        monkeypatch.setenv(key, value)

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    snapshot = _make_snapshot(run_dir)
    conditions = {
        "workspace": {
            "kind": "interactive_env",
            "provider": f"{__name__}:_FakeEnv",
            "config": {},
        },
        "result": {"kind": "env_artifacts", "artifact_name": "fake_state"},
    }
    target = LocalTarget.from_runtime(
        dict(backend="liteagent", max_turns=3, timeout=30, max_tokens=128, failure_policy="score"),
        dict(directory=run_dir, run_id="run", conditions=conditions),
    )
    task = Task("t1", digest(b"t1"), "train", {"prompt": "Solve"}, execution_input={"environment": {"seed": 1}})
    usage = UsageStats(prompt_tokens=3, completion_tokens=2, total_tokens=5, llm_calls=1)
    trace = [
        {
            "type": "model_usage",
            "status_code": None,
            "error": "Model transport/protocol failure",
            "error_stage": "response_headers",
            "error_kind": "http_protocol",
            "network_error_type": "remote_disconnect",
        }
    ]

    async def fake_arun(self, materialized_dir, task_prompt, working_dir, ctx=None):
        return "", trace, usage, "llm_error: 502 - Model gateway failed"

    monkeypatch.setattr(LiteAgentAdapter, "arun_task", fake_arun)

    with pytest.raises(AdapterError) as exc_info:
        target.execute(snapshot.snapshot_id, task, timeout=30)
    assert exc_info.value.fatal is False
    assert exc_info.value.retryable is True
    assert exc_info.value.facts["output"]["failure_kind"] == "transient"


def test_interactive_sandbox_execute_candidate_separates_candidate_and_bwrap_errors(tmp_path, monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from corsi.harness.liteagent.runtime import process as proc_mod

    @asynccontextmanager
    async def _fake_sandbox(_source, entry, request):
        yield (["fake"], request)

    class _FakeProcess:
        def __init__(self, stderr):
            self._stderr = stderr
            self.process = SimpleNamespace(returncode=1)

        async def execute(self, *_args, **_kwargs):
            return b"", self._stderr

    monkeypatch.setattr(proc_mod, "sandbox_command", _fake_sandbox)
    cfg = {
        "llm": {"model_name": "m", "model_api": "chat_completions"},
        "interactive_sandbox": True,
        "runtime_tools": {"url": "http://127.0.0.1:1/call", "token": "sim-secret-token", "tools": []},
    }

    monkeypatch.setattr(
        proc_mod,
        "ProcessRun",
        lambda: _FakeProcess(b'File "/candidate/rails/bad.py", line 1\nNameError: name AgentRail is not defined\n'),
    )
    cand_res = asyncio.run(
        proc_mod.execute_candidate(
            tmp_path,
            "prompt",
            tmp_path,
            cfg,
            model_address="http://127.0.0.1:1/v1",
            task_token="tok",
        )
    )
    assert cand_res.status == "error"
    assert cand_res.error_message.startswith("RuntimeError: LiteAgent process failed:")

    monkeypatch.setattr(proc_mod, "ProcessRun", lambda: _FakeProcess(b"bwrap: namespace failed\n"))
    infra_res = asyncio.run(
        proc_mod.execute_candidate(
            tmp_path,
            "prompt",
            tmp_path,
            cfg,
            model_address="http://127.0.0.1:1/v1",
            task_token="tok",
        )
    )
    assert infra_res.status == "error"
    assert infra_res.error_message.startswith("EnvironmentInfrastructureError: isolated LiteAgent startup failed:")
