# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline ALFWorld E2E through real LiteAgent subprocess, env_tools, HTTP simulator and grading."""

import json
import sys

import pytest

from corsi.adapters.benchmark.alfworld import process
from corsi.adapters.benchmark.alfworld.benchmark import ALFWorldBenchmark
from corsi.adapters.benchmark.alfworld.data import SMOKE_COUNTS, VERSION, selected_pins
from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.adapters.target.local import LocalTarget
from corsi.application.harness import apply_seed_overlay
from corsi.contracts.benchmark import AdapterError, Task
from corsi.harness.liteagent import materialize_benchmark
from corsi.substrate.preparation import ScoringContext
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.liteagent_http import provider
from tests.support.paths import PROJECT
from tests.support.replay import replay_server

pytestmark = [
    pytest.mark.skipif(sys.platform == "win32", reason="ALFWorld runtime requires POSIX signals"),
    pytest.mark.replay_e2e,
]

_STUB_SIMULATOR = """
import json, sys
from pathlib import Path
sys.path.insert(0, str(Path({project!r})))
from corsi.adapters.benchmark.alfworld import simulator

class FakeEpisode:
    def __init__(self, game):
        self.game = game
        self.actions = []
        self.done = False
        self.state = {{"won": False}}
        self.env = self
    def observe(self):
        return dict(observation="room", admissible_commands=[] if self.done else ["take apple", "fail500"], steps=len(self.actions), done=self.done, won=self.state["won"])
    def step(self, command):
        if command == "fail500":
            raise RuntimeError("injected simulator failure")
        self.actions.append(command)
        if command == "take apple":
            self.state["won"] = True
            self.done = True
    def close(self):
        pass

simulator.Episode = FakeEpisode
simulator.main()
"""


def _prepare_alfworld(tmp_path, monkeypatch, *, prompt="Get apple."):
    stub = tmp_path / "stub_simulator.py"
    stub.write_text(_STUB_SIMULATOR.format(project=str(PROJECT)), encoding="utf-8")
    monkeypatch.setattr(process.simulator, "__file__", str(stub))
    name, _, _ = selected_pins(SMOKE_COUNTS)[0]
    game_payload = encode({"fake_game": 1})
    sha = digest(game_payload)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    game_ref = dict(path=f"preparation/public/alfworld/{sha}.json", sha256=sha)
    (run_dir / game_ref["path"]).parent.mkdir(parents=True, exist_ok=True)
    (run_dir / game_ref["path"]).write_bytes(game_payload)
    task = Task(name, sha, "train", {"prompt": prompt}, execution_input={"environment": {"game": game_ref}})
    prepared = {
        "tasks": [task.to_record()],
        "public_artifacts": [game_ref],
        "private_artifacts": [],
        "conditions": {
            "grader_id": ALFWorldBenchmark.grader_id,
            "runtime_id": "test",
            "metrics": ALFWorldBenchmark.metrics,
            "primary_metric": "success",
            "execution": {
                "workspace": {
                    "kind": "interactive_env",
                    "provider": "corsi.adapters.benchmark.alfworld.environment:ALFWorldEnvironment",
                    "config": {"python": sys.executable},
                },
                "result": {"kind": "env_artifacts", "artifact_name": "alfworld_episode"},
                "alfworld": {"games": {name: game_ref}, "python": sys.executable},
            },
            "grading": {"versions": process.simulator.VERSIONS, "max_steps": process.simulator.LIMIT},
        },
    }
    source = materialize_benchmark(tmp_path / "candidate", profile="resources")
    from corsi.harness.registry import harness

    apply_seed_overlay(source, PROJECT / "examples/alfworld/seed", harness("liteagent"), backend="liteagent", profile="resources")
    store = SnapshotStore(run_dir, FileRules(lambda _: True, "test"))
    paths = [p.relative_to(source).as_posix() for p in source.rglob("*") if p.is_file()]
    snapshot = store.capture(source, paths)
    _ = VERSION
    return run_dir, prepared, task, snapshot


@pytest.mark.parametrize("action,expect_fail", [("take apple", False), ("fail500", True)])
def test_alfworld_full_loopback_subprocess_and_500_abort(tmp_path, monkeypatch, action, expect_fail):
    run_dir, prepared, task, snapshot = _prepare_alfworld(tmp_path, monkeypatch)
    seen_tools = []
    turns = 0

    def reply(response):
        nonlocal turns
        turns += 1
        request = requests[-1]
        seen_tools.append([t["function"]["name"] for t in request.get("tools", [])])
        results = [m["content"] for m in request["messages"] if m["role"] == "tool"]
        if not results:
            response["choices"][0].update(
                message=dict(
                    role="assistant",
                    content=None,
                    tool_calls=[
                        dict(
                            id="call-1",
                            type="function",
                            function=dict(name="alfworld_step", arguments=json.dumps({"action": action})),
                        )
                    ],
                ),
                finish_reason="tool_calls",
            )
            return
        response["choices"][0].update(
            message=dict(role="assistant", content="Done."),
            finish_reason="stop",
        )

    with provider(transform=reply) as (llm, requests):
        for key, value in {
            "OPENAI_API_KEY": llm["api_key"],
            "OPENAI_BASE_URL": llm["base_url"],
            "MODEL_NAME": llm["model_name"],
        }.items():
            monkeypatch.setenv(key, value)
        target = LocalTarget.from_runtime(
            dict(backend="liteagent", max_turns=4, timeout=30, max_tokens=128),
            dict(directory=run_dir, run_id="run", conditions=prepared["conditions"]["execution"]),
        )
        if expect_fail:
            with pytest.raises(AdapterError) as exc_info:
                target.execute(snapshot.snapshot_id, task, timeout=30)
            assert exc_info.value.fatal is True
            assert exc_info.value.facts["output"]["failure_kind"] == "configuration"
            assert "EnvironmentInfrastructureError:" in exc_info.value.facts["output"]["error"]
            assert turns == 1
            return

        result = target.execute(snapshot.snapshot_id, task, timeout=30)
        assert "answer" not in result
        assert "alfworld_episode" in result["result_artifacts"]
        assert any("alfworld_step" in tools for tools in seen_tools)
        context = ScoringContext(prepared, {}, directory=run_dir, run_id="run", root_id=snapshot.root_id)
        grader = ALFWorldBenchmark(context, prepared["conditions"]["execution"]["alfworld"])
        execution = dict(
            result,
            payload=None,
            snapshot_id=snapshot.snapshot_id,
            task_id=task.task_id,
            content_id=task.content_id,
            repetition=0,
        )
        monkeypatch.setenv("CORSI_EXECUTION_ID", "alfworld-e2e-grade")
        scored = grader.grade(task, execution, timeout=10)
        assert scored["scores"] == dict(success=1)


def test_alfworld_recorded_real_model_cassette_replay(tmp_path, monkeypatch):
    prompt = (
        "You must complete these exact steps in order: "
        "1) First call read_skill with name='alfworld'. "
        "2) Next call alfworld_step with action='take apple'. "
        "3) Finally reply 'Done.'."
    )
    run_dir, prepared, task, snapshot = _prepare_alfworld(tmp_path, monkeypatch, prompt=prompt)
    cassette = PROJECT / "tests/cassettes/agents/interactive_env_alfworld_roundtrip.jsonl"
    with replay_server(cassette, mode="replay") as srv:
        llm = srv.llm_config()
        for key, value in {
            "OPENAI_API_KEY": llm["api_key"],
            "OPENAI_BASE_URL": llm["base_url"],
            "MODEL_NAME": llm["model_name"],
        }.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setenv("CORSI_EXECUTION_ID", "alfworld-cassette-replay")
        target = LocalTarget.from_runtime(
            dict(backend="liteagent", max_turns=6, timeout=60, max_tokens=1024),
            dict(directory=run_dir, run_id="run", conditions=prepared["conditions"]["execution"]),
        )
        result = target.execute(snapshot.snapshot_id, task, timeout=60)
    assert "answer" not in result
    assert "alfworld_episode" in result["result_artifacts"]
    assert result["token_usage"]["complete"] is True
    assert len(srv.requests) >= 2
    sent_tools = {t["function"]["name"] for req in srv.requests for t in req["body"].get("tools", [])}
    assert {"read_skill", "alfworld_step"} <= sent_tools
    tool_outputs = [
        m["content"]
        for req in srv.requests
        for m in req["body"].get("messages", [])
        if m.get("role") == "tool"
    ]
    assert any("Identify the target object" in out for out in tool_outputs)
    assert any('"won": true' in out for out in tool_outputs)
    context = ScoringContext(prepared, {}, directory=run_dir, run_id="run", root_id=snapshot.root_id)
    grader = ALFWorldBenchmark(context, prepared["conditions"]["execution"]["alfworld"])
    execution = dict(
        result,
        payload=None,
        snapshot_id=snapshot.snapshot_id,
        task_id=task.task_id,
        content_id=task.content_id,
        repetition=0,
    )
    monkeypatch.setenv("CORSI_EXECUTION_ID", "alfworld-cassette-replay")
    scored = grader.grade(task, execution, timeout=10)
    assert scored["scores"] == dict(success=1)
