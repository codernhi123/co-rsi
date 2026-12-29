"""Exercise the policy controller and its actual isolated Node host."""

import gzip
import runpy
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from corsi.adapters.benchmark.games.tank.context import engine
from tests.support.paths import PROJECT

pytestmark = pytest.mark.live_env

requires_node = pytest.mark.skipif(shutil.which("node") is None, reason="Game execution requires Node.js")


@pytest.mark.skipif(not shutil.which("node"), reason="Node >=22 required")
@pytest.mark.parametrize(
    "source",
    [
        "function act(o){while(true){}}",
        "function act(o){return process.env}",
        "function act(o){return this.constructor.constructor('return process')()}",
    ],
    ids=["infinite-loop", "process-env", "constructor-escape"],
)
def test_isolated_policy_host_rejects_timeout_and_host_objects(monkeypatch, source):
    monkeypatch.setitem(sys.modules, "engine", engine)
    source_path = PROJECT / "corsi/adapters/benchmark/games/tank/context/match.py"
    Controller = runpy.run_path(str(source_path))["Controller"]
    host = Controller()
    try:
        assert host.call(dict(source=source, seed=1))["ready"]
        assert "error" in host.call(dict(observation={}))
    finally:
        host.close()
    assert host.process.poll() is not None


@pytest.mark.skipif(not shutil.which("node"), reason="Node >=22 required")
def test_isolated_policy_hosts_timeout_imports_and_no_host_objects(monkeypatch):
    monkeypatch.setitem(sys.modules, "engine", engine)
    source_path = PROJECT / "corsi/adapters/benchmark/games/tank/context/match.py"
    Controller = runpy.run_path(str(source_path))["Controller"]
    host = Controller()
    try:
        source = "let n=0; function act(o){return {speech:[String(++n)],commands:[]}}"
        assert host.call(dict(source=source, seed=1))["ready"]
        assert host.call(dict(observation={}))["action"]["speech"] == ["1"]
        assert host.call(dict(observation={}))["action"]["speech"] == ["2"]
    finally:
        host.close()


@requires_node
@pytest.mark.parametrize("game", ["tank", "tetris"])
def test_practice_native_and_python_share_frozen_role_and_budget(tmp_path, monkeypatch, game):
    import importlib
    import json
    import time
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from corsi.adapters.target.games.client import practice
    from corsi.adapters.worker.agentic.benchmark_tools import ToolSession
    from corsi.contracts.benchmark_tools import ToolContext
    from corsi.kernel.assembly import _source_snapshot
    from corsi.kernel.recipe import load_recipe

    root = PROJECT
    recipes = {"tank": "tank_arena", "tetris": "tetris_group"}
    config = load_recipe(root / "examples" / recipes[game] / "recipe.yaml").config
    snapshot = _source_snapshot(config["target"], config["scope"])
    files = {path: entry.content for path, entry in snapshot.files.items()}
    assert "context/task.json" in files
    assert any(path.endswith("learning.py") for path in files)
    cls = importlib.import_module(f"corsi.adapters.target.games.{game}").PracticeService
    benchmark = importlib.import_module(f"corsi.adapters.benchmark.games.{game}.benchmark").Benchmark
    role = cls.roles[0]
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir()
    state.mkdir()
    records = {}
    context = SimpleNamespace(
        config=dict(agent_id=role, forbidden_practice_seeds="[401,503]"), call_id="round-0", record=records.__setitem__
    )
    service = cls(
        workspace,
        state,
        SimpleNamespace(supervisor_files=files),
        context,
        dict(history_directory=tmp_path / "history", max_calls=3),
        timeout=40,
        max_bytes=4 * 1024 * 1024,
        uid=None,
    )
    monkeypatch.setenv("CORSI_GAME_PROBE_MAILBOX", str(service.mailbox))
    source = files[f"agents/{role}/{cls.policy_name}"].decode()
    arguments = dict(source=source, seed=17, seat=0, max_ticks=300)
    tool_context = ToolContext(
        context.call_id,
        workspace,
        service.deadline,
        context.record,
        None,
        {},
        tmp_path,
        4 * 1024 * 1024,
        {"session_service": service},
    )
    available = benchmark.stage_tools({})
    native = ToolSession(available, ["practice"], tool_context)

    def call(session, **overrides):
        return session.dispatch(
            dict(method="tools/call", params=dict(name="benchmark_practice", arguments=dict(arguments, **overrides)))
        )

    assert [tool["name"] for tool in native.dispatch({"method": "tools/list"})["tools"]] == ["benchmark_practice"]
    with pytest.raises(ValueError, match="not authorized"):
        call(ToolSession(available, [], tool_context))
    assert call(native, seed=401)["isError"]

    done = Event()

    def poll():
        while not done.wait(0.01):
            service(None)

    with ThreadPoolExecutor(max_workers=3) as pool:
        monitor = pool.submit(poll)
        try:
            training = pool.submit(practice, source, 17)
            result = pool.submit(call, native).result(timeout=30)
            assert not result["isError"], result
            feedback = json.loads(result["content"][0]["text"])
            sampled = training.result(timeout=30)
            full_trace = json.loads(Path(feedback["trace_path"]).read_bytes())
            assert feedback["decision_count"] == len(full_trace["decisions"])
            assert feedback["decisions"] == full_trace["decisions"][:4]
            assert full_trace["decisions"] == sampled["decisions"]
            for trace in (feedback, sampled):  # test-lint: allow-loop (checks both outputs of one practice call)
                assert trace["role"] == role and trace["decisions"]
                assert {"scores", "standings", "replay", "roster", "training"}.isdisjoint(trace)
            assert feedback["policy_sha256"] == sampled["policy_sha256"]
            assert feedback["standing"] == sampled["standing"]
            rejected = call(native)
            assert json.loads(rejected["content"][0]["text"])["error"] == "private_practice_budget"
            with pytest.raises(RuntimeError, match="private_practice_budget"):
                practice(source, 17, timeout=2)
        finally:
            done.set()
            monitor.result(timeout=5)
    assert service.calls == 3
    records = [json.loads(gzip.decompress(path.read_bytes())) for path in service.history.glob("*.json.gz")]
    assert len(records) == 3
    completed = [record for record in records if record["complete"]]
    assert len(completed) == 2
    assert all(record["decisions"] == sampled["decisions"] for record in completed)
    assert not list(tmp_path.rglob("manifest.json"))
    assert service.invoke(arguments, deadline=time.monotonic())["error"] == "private_practice_deadline"
