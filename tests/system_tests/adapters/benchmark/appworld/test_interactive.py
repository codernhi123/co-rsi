# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Selected snapshots interact through real child processes, tools, gateway and grading."""

import asyncio
import json
import sys
from pathlib import Path

import pytest

from corsi.adapters.benchmark.appworld import environment as world_env
from corsi.adapters.benchmark.appworld import session
from corsi.adapters.benchmark.appworld.benchmark import AppWorldBenchmark
from corsi.adapters.target.local import LocalTarget
from corsi.contracts.benchmark import Task
from corsi.harness.liteagent import materialize_benchmark
from corsi.substrate.preparation import PreparationContext, ScoringContext
from corsi.substrate.process.supervision import ProcessRun, process_alive
from corsi.substrate.storage.snapshot_store import FileRules, FileState, SnapshotStore, build_snapshot
from tests.support.liteagent_http import provider
from tests.support.paths import PROJECT
from tests.support.replay import replay_server
from tests.unit_tests.adapters.benchmark.appworld.test_appworld import prepared_data

pytestmark = [
    pytest.mark.skipif(sys.platform == "win32", reason="AppWorld runtime requires POSIX signals"),
    pytest.mark.replay_e2e,
]


def test_actual_agent_tool_state_receipt_and_fresh_world_per_snapshot(tmp_path, monkeypatch):
    # Substitute external AppWorld only. The shipped candidate runtime, tool,
    # HTTP transport, metering, process supervisor and evidence storage run normally.
    monkeypatch.setattr(session, "__file__", str(PROJECT / "tests/support/appworld_runtime.py"))
    processes = []

    class ObservedProcess(ProcessRun):
        def __init__(self):
            super().__init__()
            processes.append(self)

    monkeypatch.setattr(world_env, "ProcessRun", ObservedProcess)
    _, manifest = prepared_data(tmp_path)
    directory = tmp_path / "run"
    prepared = AppWorldBenchmark.prepare(
        dict(manifest=str(manifest), appworld_python=sys.executable), PreparationContext(directory, "run", "p", None)
    )
    task = Task(**next(task for task in prepared["tasks"] if task["split"] == "train"))
    source = materialize_benchmark(tmp_path / "candidate", profile="resources")
    (source / "prompts/system.md").write_text("FIRST-SNAPSHOT")
    store = SnapshotStore(directory, FileRules(lambda _: True, "test"))
    first = build_snapshot(
        {
            path.relative_to(source).as_posix(): FileState(path.read_bytes())
            for path in source.rglob("*")
            if path.is_file()
        }
    )
    store.save(first)
    second = build_snapshot(dict(first.files, **{"prompts/system.md": FileState(b"SECOND-SNAPSHOT")}), parent=first)
    store.save(second)
    observed_tools, beginnings = [], []

    def reply(response):
        request = requests[-1]
        messages = request["messages"]
        results = [m["content"] for m in messages if m["role"] == "tool"]
        observed_tools.append([tool["function"]["name"] for tool in request.get("tools", [])])
        marker = "FIRST-SNAPSHOT" if "FIRST-SNAPSHOT" in json.dumps(messages) else "SECOND-SNAPSHOT"
        if not results:
            beginnings.append(marker)
            code = "print(counter)"
        elif len(results) == 1:
            assert results[0].strip() == "0", "Each snapshot must start from its own initial world"
            code = "counter = 2; print(counter)" if marker == "FIRST-SNAPSHOT" else "counter = 1; print(counter)"
        else:
            return
        response["choices"][0].update(
            message=dict(
                role="assistant",
                content=None,
                tool_calls=[
                    dict(
                        id=f"tool-{len(results)}",
                        type="function",
                        function=dict(name="appworld_execute", arguments=json.dumps(dict(code=code))),
                    )
                ],
            ),
            finish_reason="tool_calls",
        )

    with provider(transform=reply) as (llm, requests):
        for key, value in {
            "OPENAI_API_KEY": llm["api_key"],
            "OPENAI_BASE_URL": llm["base_url"],
            "MODEL_NAME": llm["model_name"],
        }.items():
            monkeypatch.setenv(key, value)
        target = LocalTarget.from_runtime(
            dict(backend="liteagent", max_turns=3, timeout=60, max_tokens=128),
            dict(directory=directory, run_id="run", conditions=prepared["conditions"]["execution"]),
        )
        context = ScoringContext(prepared, {}, directory=directory, run_id="run", root_id=first.root_id)
        grader = AppWorldBenchmark.create(prepared, context)
        monkeypatch.setenv("CORSI_EXECUTION_ID", "appworld-test")
        values = []
        for snapshot in (first, second):  # test-lint: allow-loop (sequential two-snapshot check verifying isolated worlds and shared process tracking)
            monkeypatch.setenv("CORSI_EXECUTION_ID", "appworld-test-" + snapshot.snapshot_id)
            result = target.execute(snapshot.snapshot_id, task, timeout=60)
            assert result["token_usage"]["complete"] is True
            assert result["token_usage"]["call_count"] == 3
            assert result["token_usage"]["usage"] == dict(input_tokens=12, output_tokens=6)
            execution = dict(
                result,
                payload=result["output"],
                snapshot_id=snapshot.snapshot_id,
                task_id=task.task_id,
                content_id=task.content_id,
                repetition=0,
            )
            values.append(grader.grade(task, execution, timeout=10)["scores"]["task_goal_completion"])
    assert values == [1, 0]
    assert beginnings == ["FIRST-SNAPSHOT", "SECOND-SNAPSHOT"]
    assert observed_tools and any(tools == ["appworld_execute"] for tools in observed_tools)
    assert all(set(tools) <= {"appworld_execute"} for tools in observed_tools)
    assert len(processes) == 2
    for process in processes:
        assert process.state["scope_closed"] is True
        assert not process_alive(process.process.pid)


def test_cancel_confirms_process_exit_before_removing_private_world(tmp_path, monkeypatch):
    monkeypatch.setattr(session, "__file__", str(PROJECT / "tests/support/appworld_runtime.py"))
    processes = []

    class ObservedProcess(ProcessRun):
        async def execute(self, command, payload, **kwargs):
            self.request = json.loads(payload)
            processes.append(self)
            return await super().execute(command, payload, **kwargs)

    monkeypatch.setattr(world_env, "ProcessRun", ObservedProcess)

    async def scenario():
        env = world_env.AppWorldEnvironment.from_execution(
            dict(
                appworld_python=sys.executable,
                shared=dict(path="shared.tar.gz", sha256="0" * 64),
                conditions_id="fixture",
            ),
            directory=tmp_path,
            run_id="run",
        )
        from corsi.adapters.benchmark.appworld.benchmark import bundle as make_bundle
        from corsi.adapters.benchmark.pinned_data import digest

        data_root = tmp_path / "fixture-data"
        (data_root / "api_docs").mkdir(parents=True)
        (data_root / "api_docs/docs.json").write_text("{}")
        (data_root / "tasks/aaa_1").mkdir(parents=True)
        (data_root / "tasks/aaa_1/specs.json").write_text("{}")
        shared_bytes = make_bundle(data_root, ["api_docs/docs.json"])
        bundle_bytes = make_bundle(data_root, ["tasks/aaa_1/specs.json"])
        shared = tmp_path / "shared.tar.gz"
        bundle = tmp_path / "bundle.tar.gz"
        shared.write_bytes(shared_bytes)
        bundle.write_bytes(bundle_bytes)

        env.shared = dict(path="shared.tar.gz", sha256=digest(shared_bytes))
        task = Task("aaa_1", "cid", "train", {"prompt": "Operate apps"})
        import time

        await env.start(
            task,
            dict(bundle=dict(path="bundle.tar.gz", sha256=digest(bundle_bytes))),
            snapshot_id="snap",
            working_dir=tmp_path,
            deadline=time.time() + 30,
        )
        try:
            assert process_alive(processes[0].process.pid)
            root = Path(processes[0].request["root"])
            assert root.is_dir()
        finally:
            await env.close()
        assert processes[0].state["scope_closed"] is True
        assert not process_alive(processes[0].process.pid)
        assert not root.exists()

    asyncio.run(scenario())


def test_appworld_recorded_real_model_cassette_replay(tmp_path, monkeypatch):
    monkeypatch.setattr(session, "__file__", str(PROJECT / "tests/support/appworld_runtime.py"))
    _, manifest = prepared_data(tmp_path)
    directory = tmp_path / "run"
    prepared = AppWorldBenchmark.prepare(
        dict(manifest=str(manifest), appworld_python=sys.executable),
        PreparationContext(directory, "run", "p", None),
    )
    task = Task(**next(task for task in prepared["tasks"] if task["split"] == "train"))
    source = materialize_benchmark(tmp_path / "candidate", profile="resources")
    (source / "prompts/system.md").write_text(
        "You have the tool appworld_execute. Follow these steps strictly: "
        "1) Call appworld_execute with code='print(counter)'. "
        "2) Call appworld_execute with code='counter = 2; print(counter)'. "
        "3) Reply 'Done.'.",
        encoding="utf-8",
    )
    store = SnapshotStore(directory, FileRules(lambda _: True, "test"))
    snapshot = build_snapshot(
        {
            path.relative_to(source).as_posix(): FileState(path.read_bytes())
            for path in source.rglob("*")
            if path.is_file()
        }
    )
    store.save(snapshot)
    cassette = PROJECT / "tests/cassettes/agents/interactive_env_appworld_roundtrip.jsonl"
    with replay_server(cassette, mode="replay") as srv:
        llm = srv.llm_config()
        for key, value in {
            "OPENAI_API_KEY": llm["api_key"],
            "OPENAI_BASE_URL": llm["base_url"],
            "MODEL_NAME": llm["model_name"],
        }.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setenv("CORSI_EXECUTION_ID", "appworld-cassette-replay")
        target = LocalTarget.from_runtime(
            dict(backend="liteagent", max_turns=6, timeout=60, max_tokens=1024),
            dict(directory=directory, run_id="run", conditions=prepared["conditions"]["execution"]),
        )
        result = target.execute(snapshot.snapshot_id, task, timeout=60)
    assert "answer" not in result
    assert "appworld_state" in result["result_artifacts"]
    assert result["token_usage"]["complete"] is True
    assert len(srv.requests) >= 2
    assert all(
        [t["function"]["name"] for t in req["body"].get("tools", [])] == ["appworld_execute"]
        for req in srv.requests
    )
    context = ScoringContext(prepared, {}, directory=directory, run_id="run", root_id=snapshot.root_id)
    grader = AppWorldBenchmark.create(prepared, context)
    execution = dict(
        result,
        payload=result["output"],
        snapshot_id=snapshot.snapshot_id,
        task_id=task.task_id,
        content_id=task.content_id,
        repetition=0,
    )
    monkeypatch.setenv("CORSI_EXECUTION_ID", "appworld-cassette-replay")
    scored = grader.grade(task, execution, timeout=10)
    assert scored["scores"] == {"task_goal_completion": 1, "test_pass_rate": 1.0}
