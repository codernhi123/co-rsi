# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Optional real JiuwenSwarm processes; local HTTP only, never paid providers."""

import asyncio
import json
import os
import subprocess
from dataclasses import asdict
from pathlib import Path
from textwrap import dedent
from types import SimpleNamespace

import pytest
import yaml

from adapters.workers.jiuwenswarm import JiuwenSwarmWorker
from corsi.adapters.workers.workspace.staging import ScopeSpec, tree
from corsi.agents.jiuwenswarm import materialize_benchmark, materialize_smoke
from corsi.agents.jiuwenswarm.environment import check_environment
from corsi.agents.jiuwenswarm.runner import JiuwenSwarmAdapter
from corsi.agents.jiuwenswarm.runtime import ENTRY
from corsi.substrate.process.supervision import process_alive
from tests.support.liteagent_http import provider
from tests.support.paths import PROJECT

pytestmark = pytest.mark.live_env


@pytest.fixture(scope="module")
def native():
    directory = os.environ.get("CORSI_JIUWEN_ENVIRONMENT")
    if not directory:
        pytest.skip("Set CORSI_JIUWEN_ENVIRONMENT to a managed Linux JiuwenSwarm environment")
    # An explicitly selected but invalid environment must fail rather than skip.
    metadata = check_environment(directory)
    return {key: metadata[key] for key in ("source_dir", "python_executable")}


@pytest.fixture
def candidate(tmp_path):
    return materialize_benchmark(tmp_path / "candidate")


def call(response, name, arguments, index):
    response["choices"][0].update(
        finish_reason="tool_calls",
        message={
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": f"native-{index}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                }
            ],
        },
    )


def events(steps, kind):
    return [step["record"] for step in steps if step.get("record", {}).get("event_type") == kind]


def test_native_filesystem_reopens_closed_lock_and_requires_full_read(native, tmp_path):
    script = dedent("""
        import asyncio
        import runpy
        import sys
        from pathlib import Path

        from openjiuwen.core.sys_operation import LocalWorkConfig, OperationMode, SysOperation, SysOperationCard
        from openjiuwen.core.sys_operation.local import _rw_lock_manager
        from openjiuwen.harness.tools.filesystem import ReadFileTool, WriteFileTool

        async def exercise():
            manager = _rw_lock_manager.ReadWriteLockManager
            op = SysOperation(SysOperationCard(
                id="test-write", mode=OperationMode.LOCAL, work_config=LocalWorkConfig(),
            ))
            path = Path("editable.txt").resolve()
            path.write_text("first\\nsecond", encoding="utf-8")
            inputs = {"file_path": str(path)}
            reader = ReadFileTool(op)
            writer = WriteFileTool(op)
            # Keep the first lock alive after its lease closes to reproduce stale reuse.
            first_lock = manager.get_lock(path)
            try:
                partial = await reader.invoke(dict(inputs, limit=1))
                assert partial.success, partial.error
                write = await writer.invoke(dict(inputs, content="updated"))
                assert not write.success and "read 1 of 2" in write.error, write.error
                assert path.read_text(encoding="utf-8") == "first\\nsecond"
                last = await reader.invoke(dict(inputs, offset=1))
                assert last.success, last.error
                write = await writer.invoke(dict(inputs, content="updated"))
                assert write.success, write.error
                assert path.read_text(encoding="utf-8") == "updated"

                blank_window = Path("blank-window.txt").resolve()
                blank_window.write_text("\\n  \\nlast", encoding="utf-8")
                inputs = {"file_path": str(blank_window)}
                tail = await reader.invoke(dict(inputs, offset=2))
                assert tail.success and tail.data["line_count"] == 1
                rejected = await writer.invoke(dict(inputs, content="updated"))
                assert not rejected.success and "read 1 of 3" in rejected.error
                blanks = await reader.invoke(dict(inputs, offset=0, limit=2))
                assert blanks.success and blanks.data["line_count"] == 2, blanks.data
                assert [line.split("\\t", 1)[1] for line in blanks.data["content"].splitlines()] == ["", "  "]
                allowed = await writer.invoke(dict(inputs, content="updated"))
                assert allowed.success and blank_window.read_text(encoding="utf-8") == "updated"

                tail_first = Path("tail-first.txt").resolve()
                tail_first.write_text("first\\n" + "line\\n" * 1695, encoding="utf-8")
                inputs = {"file_path": str(tail_first)}
                last = await reader.invoke(dict(inputs, offset=1))
                assert last.success and last.data["line_count"] == 1695
                for offset in (1860, 2140):
                    past_end = await reader.invoke(dict(inputs, offset=offset))
                    assert past_end.success and past_end.data["line_count"] == 0
                    assert f"no content was returned at offset {offset}" in past_end.data["content"]
                rejected = await writer.invoke(dict(inputs, content="updated"))
                assert not rejected.success and "read 1695 of 1696" in rejected.error, rejected.error
                assert "offset=0" in rejected.error
                first = await reader.invoke(dict(inputs, offset=0, limit=1))
                assert first.success and first.data["line_count"] == 1
                allowed = await writer.invoke(dict(inputs, content="updated"))
                assert allowed.success and tail_first.read_text(encoding="utf-8") == "updated"
            finally:
                await manager.stop()
            assert first_lock.file_lock.lock_file == str(manager.get_lock_file(path))

        runtime = runpy.run_path(sys.argv[1])
        runtime["configure_filesystem_locks"](_rw_lock_manager)
        runtime["configure_filesystem_read_coverage"](ReadFileTool)
        asyncio.run(exercise())
    """)
    result = subprocess.run(
        [native["python_executable"], "-I", "-B", "-c", script, str(ENTRY)],
        cwd=tmp_path,
        env={"PATH": os.defpath, "HOME": str(tmp_path), "TMPDIR": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_prompt_loading_and_session_isolation(native, candidate, tmp_path, monkeypatch):
    from corsi.adapters.targets.harness.agent import AgentTarget
    from corsi.substrate.storage.snapshot_store import (
        FileRules,
        FileState,
        SnapshotStore,
        build_snapshot,
    )

    run_dir = tmp_path / "run"
    store = SnapshotStore(run_dir, FileRules(lambda _: True, "test"))
    task = SimpleNamespace(
        public_input={"prompt": "Provide your configured response."},
        task_id="task",
        content_id="content",
        repetition=0,
    )
    sessions = []

    def reply(response):
        text = json.dumps(requests[-1]["messages"])
        marker = next((label for label in ("ALPHA", "BETA") if f"CORSI_JIUWEN_{label}" in text), None)
        response["choices"][0]["message"]["content"] = f"CORSI_JIUWEN_{marker}" if marker else "42"

    with provider(transform=reply) as (config, requests):
        for name, key in (
            ("OPENAI_API_KEY", "api_key"),
            ("OPENAI_BASE_URL", "base_url"),
            ("MODEL_NAME", "model_name"),
        ):
            monkeypatch.setenv(name, config[key])
        target = AgentTarget(run_dir, "native-snapshots", dict(backend="jiuwenswarm", **native))
        files = {
            path.relative_to(candidate).as_posix(): FileState(path.read_bytes())
            for path in candidate.rglob("*")
            if path.is_file()
        }
        for label in ("ALPHA", "BETA"):
            marker = f"CORSI_JIUWEN_{label}"
            files["prompts/system.md"] = FileState(f"Reply with {marker}.\n".encode())
            snapshot = store.save(build_snapshot(files))
            before = len(requests)
            result = target.execute(snapshot.snapshot_id, task, timeout=120)
            output = result["output"]
            assert output["error"] is None and output["answer"].strip() == marker
            assert output["snapshot_id"] == snapshot.snapshot_id and output["task_id"] == task.task_id
            assert result["token_usage"]["complete"] and result["token_usage"]["call_count"] == 1
            assert any(marker in json.dumps(request["messages"]) for request in requests[before:])
            steps = output["trace"]
            terminal = [step["record"] for step in steps if step.get("record", {}).get("type") == "result"]
            assert len(terminal) == 1
            sessions.append(terminal[0]["session_id"])
            life = next(step["lifecycle"] for step in steps if step.get("type") == "process_lifecycle")
            assert life["scope_closed"] and life["process_exited"] and life["cleanup_error"] is None
    assert len(requests) >= 2 and len(set(sessions)) == 2


@pytest.mark.parametrize("label", ["ALPHA", "BETA"])
def test_selected_skill_is_read_and_preserved(native, candidate, tmp_path, label):
    marker = f"SKILL_{label}_86d19c"
    skill = candidate / "skills/calibration/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(
        "---\nname: calibration\ndescription: Calibration response rule.\n---\n"
        f"For calibration, reply with exactly {marker}.\n"
    )
    before = tree(candidate)

    def reply(response):
        if not requests[-1].get("stream"):
            return  # Native capability probes precede the actual Agent turn.
        if not any(message["role"] == "tool" for message in requests[-1]["messages"]):
            mounted = list(work.glob("jw_*/d/agent/workspace/skills/calibration/SKILL.md"))
            assert len(mounted) == 1 and mounted[0].read_bytes() == skill.read_bytes()
            call(response, "read_file", {"file_path": str(mounted[0])}, 1)
        else:
            assert marker in json.dumps(requests[-1]["messages"])
            response["choices"][0]["message"]["content"] = marker

    with provider(transform=reply) as (config, requests):
        work = tmp_path / "work"
        work.mkdir()
        output, steps, usage, error = JiuwenSwarmAdapter(config, **native).run_task(candidate, "Calibrate.", work)
    assert error is None and output.strip() == marker and not usage.usage_unknown
    assert tree(candidate) == before and len(requests) >= 2
    reads = events(steps, "chat.tool_call")
    assert any(row["payload"]["tool_call"]["name"] == "read_file" for row in reads)
    assert any(
        row["payload"].get("success") and marker in row["payload"].get("rendered_result", "")
        for row in events(steps, "chat.tool_result")
    )


def test_worker_ask_edit_readback_and_replay(native, candidate, tmp_path, monkeypatch):
    # Core stores its SQLite file locks under the native process's temp root.
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    (candidate / "notes.txt").write_text("Read-only note")
    (candidate / "no_access.txt").write_text("NoAccess sentinel")
    before = tree(candidate)
    new_prompt = "Follow the user's requested format. CORSI_EDITED"
    phase = ["ask"]

    def reply(response):
        if phase[0] == "edit" and requests[-1].get("stream"):
            count = sum(message["role"] == "tool" for message in requests[-1]["messages"])
            if count < 3:
                name = "write_file" if count == 1 else "read_file"
                arguments = {"file_path": "prompts/system.md"}
                if count == 1:
                    arguments["content"] = new_prompt
                call(response, name, arguments, count)

    with provider(transform=reply) as (config, requests):
        worker = JiuwenSwarmWorker(config, **native)
        assert worker.ask("Explain the output format problem.").strip() == "42"
        phase[0] = "edit"
        assert worker.edit(
            candidate,
            "Read, edit and read back prompts/system.md.",
            ScopeSpec(
                ["prompts/system.md"],
                ["notes.txt"],
                ["no_access.txt", "agent.yaml", "config/**", "components.yaml"],
            ),
        ) == ["prompts/system.md"]
        steps = worker.records[-1]["steps"]
        names = [row["payload"]["tool_call"]["name"] for row in events(steps, "chat.tool_call")]
        assert names == ["read_file", "write_file", "read_file"]
        assert [row["payload"]["success"] for row in events(steps, "chat.tool_result")] == [True, True, True]
        assert all(not row["usage"].usage_unknown and row["error"] is None for row in worker.records)
        phase[0] = "replay"
        work = tmp_path / "replay"
        work.mkdir()
        output, _, usage, error = JiuwenSwarmAdapter(config, **native).run_task(candidate, "Compute 6 * 7.", work)
        assert new_prompt in json.dumps(requests[-1]["messages"])
        assert output.strip() == "42" and error is None and not usage.usage_unknown
    after = tree(candidate)
    assert after["prompts/system.md"].decode() == new_prompt
    assert [name for name in before if before[name] != after.get(name)] == ["prompts/system.md"]
    assert set(before) == set(after)


class FaultEndpoint:
    def __init__(self, reject=False):
        self.reject = reject
        self.server = None
        self.base = None
        self.seen, self.disconnected = asyncio.Event(), asyncio.Event()
        self.writers = set()

    async def __aenter__(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        self.base = f"http://127.0.0.1:{self.server.sockets[0].getsockname()[1]}/v1"
        return self

    async def handle(self, reader, writer):
        self.writers.add(writer)
        try:
            headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 20)
            length = next(
                (
                    int(line.split(b":", 1)[1])
                    for line in headers.split(b"\r\n")
                    if line.lower().startswith(b"content-length:")
                ),
                0,
            )
            if length:
                await reader.readexactly(length)
            self.seen.set()
            if self.reject:
                body = json.dumps(
                    {
                        "error": {
                            "message": "Local authentication failure",
                            "type": "authentication_error",
                            "code": "invalid_api_key",
                        }
                    }
                ).encode()
                writer.write(
                    b"HTTP/1.1 401 Unauthorized\r\nContent-Type"
                    b": application/json\r\nContent-Length: "
                    + str(len(body)).encode()
                    + b"\r\nConnection: close\r\n\r\n"
                    + body
                )
                await writer.drain()
            else:
                await reader.read()
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
            self.writers.discard(writer)
            self.disconnected.set()

    async def __aexit__(self, *args):
        self.server.close()
        await self.server.wait_closed()
        for writer in list(self.writers):
            writer.close()
        await asyncio.sleep(0)


@pytest.mark.parametrize("case", ["timeout", "cancel", "http_401"])
def test_fault_cleanup_and_incomplete_usage(native, candidate, tmp_path, case):
    async def exercise():
        work = tmp_path / "work"
        work.mkdir()
        async with FaultEndpoint(reject=case == "http_401") as endpoint:
            target = JiuwenSwarmAdapter(
                {
                    "api_key": "local-fault-key",
                    "base_url": endpoint.base,
                    "model_name": "local-fault",
                    "max_tokens": 32,
                },
                **native,
                timeout=25 if case == "timeout" else 60,
                run_timeout=90,
                runs_root=tmp_path / "runs",
            )
            task = asyncio.create_task(target.arun_task(candidate, "Reply briefly.", work))
            try:
                if case == "cancel":
                    await asyncio.wait_for(endpoint.seen.wait(), 40)
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                    files = list((tmp_path / "runs").glob("*/adapter_result.json"))
                    assert len(files) == 1
                    audit = json.loads(files[0].read_text())
                    life, usage = audit["lifecycle"], audit["usage"]
                else:
                    _, steps, stats, error = await asyncio.wait_for(task, 120)
                    life = next(step["lifecycle"] for step in steps if step.get("type") == "process_lifecycle")
                    usage = asdict(stats)
                    assert error is not None
                    if case == "http_401":
                        assert any(
                            step.get("record", {}).get("type") == "result" and step["record"].get("status") == "failed"
                            for step in steps
                        )
                assert endpoint.seen.is_set()
                await asyncio.wait_for(endpoint.disconnected.wait(), 5)
                assert (
                    life["termination_reason"]
                    == {"timeout": "timeout", "cancel": "cancelled", "http_401": "exited"}[case]
                )
                assert life["pid"] is not None and not process_alive(life["pid"])
                assert life["scope_assigned"] and life["scope_closed"] and life["process_exited"]
                assert life["cleanup_error"] is None and usage["usage_unknown"] is True
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    asyncio.run(exercise())


def test_public_experiment_recipe_eval_and_resume(native, tmp_path, monkeypatch):
    from corsi.kernel.assembly import create_run, resume_run
    from corsi.kernel.recipe import load_recipe
    from corsi.run.experiment import prepare_experiment
    from corsi.substrate.reporting import read_report
    from tests.unit_tests.run.synthetic_benchmark_plan import install_synthetic_benchmark

    install_synthetic_benchmark(monkeypatch)
    base = PROJECT / "examples/searchqa_harness/variants/jiuwenswarm-sampled/jiuwenswarm-searchqa-component-prompt.yaml"
    experiment = tmp_path / "experiment.yaml"
    config = yaml.safe_load(base.read_text())
    config.update(orchestrator=dict(use="evaluation", operators={}))
    config.pop("scope", None)
    config.pop("worker", None)
    config["evaluation"]["benchmark"]["config"]["counts"] = dict(train=1, val=1, test=1)
    config["loop"]["max_attempts"] = 0
    config["target"] = dict(
        kind="agent",
        backend="jiuwenswarm",
        resources="text",
        environment=os.environ["CORSI_JIUWEN_ENVIRONMENT"],
        system_prompt="Use the exact answer format. CORSI_EXPERIMENT_PROMPT",
        runtime=dict(max_tokens=1024, max_turns=3, timeout=160, prompt_profile="qa_text_v1"),
    )
    experiment.write_text(yaml.safe_dump(config))
    with provider() as (llm, requests):
        for name, key in (
            ("OPENAI_API_KEY", "api_key"),
            ("OPENAI_BASE_URL", "base_url"),
            ("MODEL_NAME", "model_name"),
        ):
            monkeypatch.setenv(name, llm[key])
        recipe_path = prepare_experiment(experiment, tmp_path / "prepared", offline=True)
        recipe = load_recipe(recipe_path)
        assert recipe.config["target"]["adapter"]["name"] == "LocalTarget"
        assert recipe.config["worker"] is None
        selection = yaml.safe_load((recipe_path.parent / "source/agent.yaml").read_text())
        assert selection["skills"] == selection["tools"] == []
        assert not requests
        run_dir = tmp_path / "run"
        with create_run(recipe, run_dir=run_dir) as run:
            root_id = run.root_id
            result = run.evaluate(root_id, "train", evaluation_id="resource-proof")
        assert any("CORSI_EXPERIMENT_PROMPT" in json.dumps(request["messages"]) for request in requests)
        assert result["snapshot_id"] == root_id
        previous_calls = len(requests)
        with resume_run(run_dir) as run:
            assert run.evaluate(root_id, "train", evaluation_id="resource-proof") == result
        assert len(requests) == previous_calls
    report = read_report(run_dir)
    assert report["root_id"] == root_id
    assert len(report["evaluations"]) == 1


def test_legacy_zero_skills_keeps_explicit_selection(native, tmp_path):
    candidate = materialize_smoke(tmp_path / "legacy")
    work = tmp_path / "work"
    work.mkdir()
    seen_tools = []
    with provider() as (config, requests):
        target = JiuwenSwarmAdapter(config, **native)
        answer, steps, _, error = target.run_task(candidate, "Reply 42.", work)
        assert error is None and answer.strip() == "42"
        seen_tools = [request.get("tools") for request in requests if request.get("stream")]
    assert seen_tools and not any(seen_tools)
    assert not events(steps, "chat.tool_call")


def test_continuous_session_starts_runtime_and_resumes_history(native, tmp_path, monkeypatch):
    from adapters.workers.jiuwenswarm.session import (
        JiuwenSwarmSessionDriver,
    )
    from corsi.adapters.workers.continuous_session.manager import SessionManager

    driver = JiuwenSwarmSessionDriver()
    source = Path(native["source_dir"])
    scope = tmp_path / "session"
    previous = None
    with provider() as (model, requests):
        monkeypatch.setenv("TEST_JIUWEN_KEY", model["api_key"])
        monkeypatch.setenv("TEST_JIUWEN_BASE", model["base_url"])
        config = dict(
            source_dir=str(source),
            core_source_dir=str(source.parent / "agent-core"),
            python_executable=native["python_executable"],
            api_key_env="TEST_JIUWEN_KEY",
            base_url_env="TEST_JIUWEN_BASE",
            timeout=90,
        )
        manager = SessionManager(scope, scope_id="native-runtime-test", binding="a" * 64, backend="jiuwenswarm")
        for index in (1, 2):
            work, state = tmp_path / f"work-{index}", tmp_path / f"state-{index}"
            work.mkdir()
            state.mkdir()
            prompt = state / "TASK.md"
            marker = f"CORSI_CONTINUOUS_TURN_{index}"
            prompt.write_text(f"Reply with 42. Turn marker: {marker}", encoding="utf-8")
            with manager.turn(attempt_id=f"attempt-{index}", parent_snapshot=str(index) * 64) as lease:
                turn = dict(
                    lease.turn,
                    directory=str(scope),
                    driver=config,
                    model=model["model_name"],
                    history_policy="best_effort",
                    max_product_bytes=1024 * 1024,
                )
                result = driver.run_turn(turn, work, prompt, state)
                lease.validate_delivery()
            assert any(marker in json.dumps(request["messages"]) for request in requests)
            assert result["resumed"] == (index == 2)
            if previous is not None:
                assert result["native_session_id"] == previous
            previous = result["native_session_id"]
