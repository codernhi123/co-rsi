# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real HTTP and subprocess checks across standalone and packaged plugin boundaries."""

import json
import shutil
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from corsi.application.assistant_store import frontend_archive, run_parent
from corsi.lab.server import load_api, make_server
from tests.support.paths import PROJECT
from tests.support.rsi_lab import PLUGIN, RecordBuilder, load

pytestmark = pytest.mark.replay_e2e


@contextmanager
def serving(server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def request(url, body=None, headers=None, *, timeout=10):
    req = Request(
        url,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        response = build_opener(ProxyHandler({})).open(req, timeout=timeout)
    except HTTPError as error:
        response = error
    with response:
        data = response.read()
        return response.status, json.loads(data) if "application/json" in response.headers.get(
            "Content-Type", ""
        ) else data


@pytest.fixture
def root(tmp_path):
    for part in ("corsi", "examples"):
        (tmp_path / part).mkdir(parents=True)
    return tmp_path


@pytest.mark.skipif(sys.platform == "win32", reason="宿主运行需要 POSIX 进程组")
def test_same_name_process_control_is_scoped_to_selected_workspace(tmp_path, monkeypatch):
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    monkeypatch.chdir(first)
    server = make_server(port=0)
    core = server.api.load_core()
    core.models.storage.register_workspace(second)
    script = """
import pathlib, signal, sys, time
signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
pathlib.Path(sys.argv[1]).touch()
time.sleep(30)
"""
    job = dict(run_name="demo", host=True, status="running")
    with serving(server) as url:
        try:
            # Both roots must share one live process.
            for root in (first, second):  # test-lint: allow-loop
                core.save_jobs(root, {"jobs": {"demo": job}})
                assert core.execution_state(root, "demo", job)["status"] == "unknown"
                ready = root / "ready"
                argv = [sys.executable, "-c", script, str(ready)]
                command = dict(step="run", host=True, log=str(root / "process.log"), argv=argv)
                core.launch_pipeline(root, "demo", [command])
                deadline = time.monotonic() + 5
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                assert ready.exists()
            # Stop both jobs on the same server.
            for root in (first, second):  # test-lint: allow-loop
                code, result = request(url + "/api/stop", dict(root=str(root), name="demo"))
                assert code == 200 and result["status"] == "stopping", result
                deadline = time.monotonic() + 5
                while core.read_jobs(root)["jobs"]["demo"]["status"] != "stopped" and time.monotonic() < deadline:
                    time.sleep(0.02)
                assert core.read_jobs(root)["jobs"]["demo"]["status"] == "stopped"
                core._PIPELINES[root, "demo"].join(timeout=2)
                assert not core._PIPELINES[root, "demo"].is_alive()
                if root == first:
                    assert core.execution_state(second, "demo", job) == dict(status="running", source="process")
        finally:
            for root in (first, second):
                process = core._PROCESSES.get((root, "demo"))
                if process is not None and process.poll() is None:
                    process.terminate()
                    process.wait(timeout=5)


def test_same_names_isolate_docker_steps_and_assistant_streams(tmp_path, monkeypatch):
    api = load_api()
    core = api.load_core()
    assistant = api.load_experiment_assistant()
    first, second = tmp_path / "first", tmp_path / "second"
    monkeypatch.setattr(core, "_image_python", lambda _: "python")
    monkeypatch.setattr(core, "docker_text", lambda *args, **kwargs: None)
    names = []
    # Compare simultaneous jobs with identical names.
    for root in (first, second):  # test-lint: allow-loop
        root.mkdir()
        (command,) = core.build_pipeline(root, "demo", "recipe.yaml", "test:1", None, ("run",))
        container = command["argv"][command["argv"].index("--name") + 1]
        assert container == command["container"]
        names.append(container)
    assert names[0] != names[1]
    assert "rsi-step-demo-run" in core._execution_names("demo", {"status": "running"}, None)
    state = dict(id="a" * 32, status="planning", revision=1)
    directory = first / state["id"]
    assistant._update_live_stream(directory, 1, {"stream": {"text": "first only"}}, None)
    try:
        assert assistant._public(core, directory, state)["stream"]["text"] == "first only"
        assert "stream" not in assistant._public(core, second / state["id"], state)
    finally:
        assistant._LIVE_STREAMS.pop(directory, None)


def test_http_reads_existing_plugin_records_without_conversion(root, monkeypatch):
    server = make_server(root, 0)
    core = server.api.load_core()
    monkeypatch.setattr(core, "_container_index", lambda _root: {})
    monkeypatch.setattr(core, "_docker_bin", lambda: None)
    run = RecordBuilder(root / "local_runs/old-plugin/run")
    run.fact("attempt_started", attempt_id="attempt-1")
    run.call("completed", terminal=True)
    run.call("interrupted")
    run.runtime("run:finished", dict(status="completed", reason="attempt_limit"))
    shutil.copytree(run.directory.parent, root / "local_runs/second-plugin")
    jobs = core.lab_state_dir(root) / "jobs.json"
    original_jobs = {"jobs": {"old-plugin": {"status": "stopped", "experiment": "removed-template.yaml"}}}
    jobs.write_text(json.dumps(original_jobs), encoding="utf-8")
    archive_before = (run.directory / "archive.jsonl").read_bytes()
    # Both entry points load the same shared core, not a reimplementation.
    legacy = load("legacy_parity", PLUGIN / "tools/rsi_lab_api.py")
    assert legacy.load_core() is core
    with serving(server) as base:
        for path, query in (  # test-lint: allow-loop (sweeps read-only API endpoints on one live server)
            ("/api/runs", {}),
            ("/api/run", {"name": "old-plugin"}),
            ("/api/events", {"name": "old-plugin"}),
            ("/api/jobs", {}),
            ("/api/compare", {"names": "old-plugin,second-plugin"}),
        ):
            from urllib.parse import urlencode

            expected = legacy.dispatch("GET", path, query, default_root=str(root))
            status, actual = request(base + path + "?" + urlencode(query))
            assert status == 200 and actual["success"], actual
            # Refresh time is an observation of each request, not archived data.
            for payload in (actual, expected):
                if isinstance(payload.get("sync"), dict):
                    payload["sync"].pop("refreshed_at", None)
            assert actual == expected
        status, detail = request(base + "/api/run?name=old-plugin")
        assert {row["call_id"] for row in detail["calls"]} == {"completed", "interrupted"}
        assert detail["execution"]["status"] == "stopped"
        assert request(base + "/")[1] == (PROJECT / "corsi/lab/static/index.html").read_bytes()
        assert b"native fetch" in request(base + "/host-bridge.js")[1]
        for asset in (  # test-lint: allow-loop (checks assets on one live server)
            "/agent-view.js",
            "/agent-view.css",
            "/assistant-store.js",
            "/agent.js",
            "/experiment-assistant.js",
        ):
            assert request(base + asset)[0] == 200
        for game in ("tank", "kitchen", "tetris", "werewolf"):  # test-lint: allow-loop (checks assets on one live server)
            assert request(base + f"/games/{game}.html")[0] == 200
        assert request(base + "/games/player.js")[0] == 200
        assert request(base + "/api/meta")[1]["capabilities"]["assistant"] is True
    assert json.loads(jobs.read_bytes()) == original_jobs
    assert (run.directory / "archive.jsonl").read_bytes() == archive_before


def test_local_http_rejects_cross_origin_root_escape_and_static_escape(root):
    with serving(make_server(root, 0)) as base:
        assert request(base + "/api/meta", headers={"Origin": "https://example.org"})[0] == 403
        assert request(base + "/api/jobs", {"root": str(root.parent)})[0] == 400
        assert request(base + "/%2e%2e/server.py")[0] == 404
        assert request(base + "/api/unknown")[0] == 400


def test_standalone_harness_enrollment_is_explicit_per_role_and_persistent(root, monkeypatch):
    import shutil

    server = make_server(root, 0)
    core = server.api.load_core()
    available = set()
    monkeypatch.setattr(shutil, "which", lambda cmd: f"/usr/local/bin/{cmd}" if cmd in available else None)
    with serving(server) as base:
        endpoint = base + "/api/harnesses"
        first = request(base + "/api/bootstrap?light=1")[1]
        assert [r["id"] for r in first["capabilities"]["planners"]["runtimes"]] == ["liteagent"]
        assert [r["id"] for r in first["harnesses"]["items"] if r["connected"]] == ["liteagent"]
        assert request(endpoint, dict(action="disconnect", id="liteagent", revision=""))[0] == 400
        assert request(endpoint, dict(action="connect", id="codex", revision=""))[0] == 400
        available.update(("jiuwenswarm-app", "jiuwenswarm-acp"))
        checked = request(endpoint, dict(action="check"))[1]["harnesses"]
        assert checked["revision"] == ""
        connect = dict(action="connect", id="jiuwenswarm", revision="")
        result = request(endpoint, connect)[1]
        assert result["success"], result
        assert request(endpoint, connect)[0] == 400
        data = result["harnesses"]
        config = dict(
            revision="",
            profiles=[dict(id="a", name="A", model="m", api_key="dummy-only", base_url="http://127.0.0.1:8787/v1")],
            default_id="a",
            roles={"target": {"backend": "jiuwenswarm"}},
        )
        assert request(base + "/api/settings", {"model_config": config})[0] == 200
        assert request(endpoint, dict(action="disconnect", id="jiuwenswarm", revision=data["revision"]))[0] == 400
        registry = core.models.directory(root) / "harnesses.json"
        assert "dummy-only" not in registry.read_text(encoding="utf-8")
        assert request(endpoint, dict(id="jiuwenswarm", action="install", confirm=True, revision=data["revision"]))[0] == 400
        assert request(base + "/api/start", dict(harness_revision="", confirm=True))[0] == 400
    assert core.models.registry.get() is None


def test_harness_models_precedence_disconnect_and_frozen_worker(root, monkeypatch):
    import shutil

    server = make_server(root, 0)
    core, registry = server.api.load_core(), server.registry
    commands = {"jiuwenswarm-app", "jiuwenswarm-acp"}
    monkeypatch.setattr(shutil, "which", lambda cmd: f"/usr/local/bin/{cmd}" if cmd in commands else None)
    try:
        profiles = [dict(id=k, name=k, model=k, api_key="dummy", base_url="http://localhost:1234") for k in "abcd"]
        data = dict(revision="", profiles=profiles, roles={}, default_id="a")
        config = core.models.save(root, core.read_settings(root), data, core.write_managed_json)
        change = dict(action="connect", id="jiuwenswarm", profile="b", revision="")
        fresh = registry.change(change)
        token = core.models.registry.set(registry)
        try:

            def selected(override=""):
                return core.models.selected(config, "target", override, "jiuwenswarm")["id"]

            assert selected() == "b"
            config["roles"]["target"]["profile"] = "c"
            assert selected() == "c"
            assert selected("d") == "d"
            registry.change(dict(action="disconnect", id="jiuwenswarm", revision=fresh["revision"]))
            experiment = dict(target=dict(kind="agent", backend="liteagent"), worker=dict(backend="jiuwenswarm"))
            with pytest.raises(ValueError, match="尚未接入"):
                registry.validate_experiment(experiment)
            registry.validate_experiment(dict(experiment, loop={"max_attempts": 0}))
            with pytest.raises(ValueError, match="尚未接入"):
                registry.validate_experiment(dict(agent=dict(backend="jiuwenswarm")))
        finally:
            core.models.registry.reset(token)
    finally:
        server.server_close()


def test_workspace_owner_rejects_second_process(root):
    server = make_server(root, 0)
    try:
        code = "from corsi.lab.server import make_server; import sys; make_server(sys.argv[1], 0)"
        result = subprocess.run(
            [sys.executable, "-c", code, str(root)], cwd=PROJECT, capture_output=True, text=True, timeout=15
        )
        assert result.returncode != 0 and "WorkspaceBusy" in result.stderr
    finally:
        server.server_close()


def test_legacy_completed_job_without_exit_receipt_stays_unknown_without_docker(root, monkeypatch):
    api = load_api()
    core = api.load_core()
    monkeypatch.setattr(core, "_docker_bin", lambda: None)
    result = core.execution_state(root, "old", dict(status="completed", containers={"run": "original-container"}))
    assert result["status"] == "unknown" and result["error"] == "缺少已确认的退出码"


def test_plugin_package_contains_shared_sources_and_installs_idempotently(tmp_path):
    deploy = load("standalone_deploy", PLUGIN / "deploy.py")
    assert deploy.install(PLUGIN, upgrade=True)["status"] == "unchanged"
    destination = tmp_path / "plugin"
    assert deploy.install(destination)["status"] == "installed"
    assert deploy.install(destination, upgrade=True)["status"] == "unchanged"
    assert (destination / "frontend/dist/app.js").read_bytes() == (
        PROJECT / "corsi/lab/static/app.js"
    ).read_bytes()
    for asset in ("agent-view.js", "agent-view.css", "assistant-store.js", "agent.js", "experiment-assistant.js"):  # test-lint: allow-loop (checks installed assets in one destination dir)
        assert (destination / f"frontend/dist/{asset}").read_bytes() == (
            PROJECT / f"corsi/lab/static/{asset}"
        ).read_bytes()
    assert (destination / "tools/rsi_lab_experiment_assistant.py").read_bytes() == (
        PROJECT / "corsi/lab/tools/rsi_lab_experiment_assistant.py"
    ).read_bytes()
    assert (destination / "frontend/dist/host-bridge.js").read_bytes() == (
        PLUGIN / "frontend/dist/host-bridge.js"
    ).read_bytes()
    assert (destination / "tools/rsi_lab_core.py").read_bytes() == (
        PROJECT / "corsi/lab/tools/rsi_lab_core.py"
    ).read_bytes()
    assert (destination / "tools/rsi_lab_game.py").read_bytes() == (
        PROJECT / "corsi/lab/tools/rsi_lab_game.py"
    ).read_bytes()
    assert (destination / "frontend/dist/games/player.js").read_bytes() == (
        PROJECT / "corsi/lab/static/games/player.js"
    ).read_bytes()
    packaged = load("packaged_lab", destination / "tools/rsi_lab_api.py")
    assert Path(packaged.load_core().__file__).parent == destination / "tools"


def test_http_light_bootstrap_and_archive_copy_lifecycle(root, monkeypatch):
    server = make_server(root, 0)
    core = server.api.load_core()
    monkeypatch.setattr(core, "_container_index", lambda _root: {})
    monkeypatch.setattr(core, "_docker_bin", lambda: None)
    run = RecordBuilder(root / "local_runs/imports/old")
    run.fact("run_started")
    stat = (run.directory / "archive.jsonl").stat()
    (run.directory / ".rsi-lab-archive-copy.json").write_text(
        json.dumps(
            {
                "kind": "archive-copy",
                "status": "completed",
                "archive_signature": [stat.st_size, stat.st_mtime_ns],
            }
        ),
        encoding="utf-8",
    )
    with serving(server) as base:
        status, boot = request(f"{base}/api/bootstrap?root={root}&light=1")
        assert status == 200 and boot["success"] and boot["catalog_pending"]
        assert boot["platform_root"] == str(root.resolve())
        assert "settings" in boot and "agent_backends" in boot

        status, runs = request(f"{base}/api/runs")
        assert status == 200 and runs["success"]
        row = next(item for item in runs["runs"] if item["name"] == "imports/old")
        assert row["status"] == "completed" and row["execution"]["source"] == "archive_copy"

        status, detail = request(f"{base}/api/run?name=imports/old")
        assert status == 200 and detail["status"] == "completed"

        run.fact("attempt_started", attempt_id="new-attempt")
        status, refreshed = request(f"{base}/api/runs")
        assert status == 200 and refreshed["success"]
        updated = next(item for item in refreshed["runs"] if item["name"] == "imports/old")
        assert updated["status"] == "unknown"


def test_http_overview_catalog_and_lazy_call_record(root, monkeypatch):
    server = make_server(root, 0)
    core = server.api.load_core()
    monkeypatch.setattr(core, "_container_index", lambda _root: {})
    monkeypatch.setattr(core, "_docker_bin", lambda: None)
    # An earlier server in this process may have cached the host's Docker records.
    monkeypatch.setattr(core, "_PS_CACHE", {})
    monkeypatch.setattr(core, "_VOLUME_CACHE", {})
    run = RecordBuilder(root / "local_runs/old-plugin/run")
    run.fact("snapshot_recorded", snapshot=dict(snapshot_id="root-snap"))
    run.fact(
        "evaluation_recorded",
        evaluation_id="baseline",
        purpose="val",
        snapshot=dict(snapshot_id="root-snap"),
        metrics=dict(score=0.5),
        metadata=dict(complete=True),
    )
    run.runtime("call:attempt-0:optimize:identity", dict(input="large-payload-" * 50))
    run.call("attempt-0:optimize", terminal=True)
    with serving(server) as base:
        status, boot = request(f"{base}/api/bootstrap?root={root}&refresh=1")
        assert status == 200 and boot["success"] and "experiments" in boot
        status, cached_boot = request(f"{base}/api/bootstrap?root={root}")
        assert status == 200 and cached_boot["catalog_cached"] is True

        def forbidden(*_args, **_kwargs):
            pytest.fail("Overview must use light event summaries, not full detail or container copies")

        with monkeypatch.context() as overview_guard:
            overview_guard.setattr(core, "_read_archive", forbidden)
            overview_guard.setattr(core, "sync_container_run", forbidden)
            status, listing = request(f"{base}/api/runs?root={root}&summary=1")
            assert status == 200 and listing["success"]
            (record,) = listing["runs"]
            assert record["name"] == "old-plugin"
            assert record["summary"]["val"] == {"score": 0.5}
            assert "large-payload-" not in json.dumps(listing)
            status, overview = request(f"{base}/api/overview?root={root}&limit=5")
        assert status == 200 and overview["success"] and overview["total"] == 1
        assert overview["board"][0]["name"] == "old-plugin"
        assert overview["board"][0]["score"] == 0.5

        status, detail = request(f"{base}/api/run?root={root}&name=old-plugin")
        assert status == 200 and detail["success"]
        assert "result" not in detail["calls"][0]

        status, record = request(
            f"{base}/api/call-record?root={root}&name=old-plugin&call_id=attempt-0:optimize&max_bytes=40"
        )
        assert status == 200 and record["success"] and record["has_more"]
        assert len(record["text"]) == 40 and record["next_offset"] == 40


def test_http_experiment_preview_and_validation(root, monkeypatch):
    import yaml

    from tests.support.recipe import offline_recipe

    server = make_server(root, 0)
    core = server.api.load_core()
    monkeypatch.setattr(core, "_container_index", lambda _root: {})
    monkeypatch.setattr(core, "_docker_bin", lambda: None)
    (root / "examples/demo/seed").mkdir(parents=True)
    (root / "examples/demo/seed/solver.py").write_text("def solve():\n    return 1\n", encoding="utf-8")
    (root / "examples/demo/recipe.yaml").write_text(yaml.safe_dump(offline_recipe()), encoding="utf-8")
    (root / "examples/demo/rsi-lab-artifact.yaml").write_text(
        "title: Demo\nrelative_paths: [target.source]\nruntime_image: offline:local\n",
        encoding="utf-8",
    )
    (root / "corsi/application/catalog").mkdir(parents=True, exist_ok=True)
    (root / "corsi/application/catalog/catalog.yaml").write_text(
        yaml.safe_dump({"configurations": {}, "artifacts": {"demo": "examples/demo/rsi-lab-artifact.yaml"}}),
        encoding="utf-8",
    )
    with serving(server) as base:
        status, boot = request(f"{base}/api/bootstrap?root={root}")
        assert status == 200 and boot["success"]
        assert any(item["path"] == "artifact:demo" for item in boot["experiments"])

        status, preview = request(
            f"{base}/api/experiment",
            body={
                "root": str(root),
                "base": "artifact:demo",
                "name": "demo-preview",
                "optimization_object": "artifact",
                "editable_paths": ["solver.py"],
                "max_attempts": 1,
                "action": "preview-yaml",
            },
        )
        assert status == 200 and preview["preview"] and "max_attempts: 1" in preview["content"]

        status, bad = request(
            f"{base}/api/experiment",
            body={"root": str(root), "base": "artifact:../escape", "name": "bad"},
        )
        assert status >= 400 and not bad["success"]


def test_http_local_model_runner_subprocess_stop_and_resume(root, monkeypatch):
    server = make_server(root, 0)
    core = server.api.load_core()
    local_model = core._local_model_module()
    monkeypatch.setattr(core, "_container_index", lambda _root: {})
    monkeypatch.setattr(core, "_docker_bin", lambda: None)

    (root / "examples/live_model").mkdir(parents=True)
    (root / "examples/live_model/rsi-lab-model.yaml").write_text(
        "title: Live Model E2E\nrunner: live-e2e-model\ndescription: Real HTTP + host subprocess E2E\n",
        encoding="utf-8",
    )
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config/official_cases.json").write_text(
        json.dumps(
            {
                "configurations": {},
                "artifacts": {},
                "models": {"live_model": "examples/live_model/rsi-lab-model.yaml"},
            }
        ),
        encoding="utf-8",
    )
    worker_script = root / "live_model_worker.py"
    worker_script.write_text(
        "\n".join(
            [
                "import argparse, json, signal, sys, time",
                "from pathlib import Path",
                "parser = argparse.ArgumentParser()",
                "parser.add_argument('--state', required=True)",
                "parser.add_argument('--resume', action='store_true')",
                "args = parser.parse_args()",
                "state_path = Path(args.state)",
                "def write_state(payload):",
                "    tmp = state_path.with_suffix('.tmp')",
                "    tmp.write_text(json.dumps(payload), encoding='utf-8')",
                "    tmp.replace(state_path)",
                "if args.resume:",
                "    prior = json.loads(state_path.read_text(encoding='utf-8'))",
                "    write_state({'stage': 'completed', 'val_acc': 0.88, 'resumed_from': prior.get('stage')})",
                "    sys.exit(0)",
                "stop = False",
                "def on_sigint(_sig, _frame):",
                "    global stop",
                "    stop = True",
                "signal.signal(signal.SIGINT, on_sigint)",
                "if hasattr(signal, 'SIGBREAK'):",
                "    signal.signal(signal.SIGBREAK, on_sigint)",
                "write_state({'stage': 'sft_round_1', 'val_acc': 0.42})",
                "deadline = time.monotonic() + 30",
                "while not stop and time.monotonic() < deadline:",
                "    time.sleep(0.05)",
                "write_state({'stage': 'paused', 'val_acc': 0.42})",
                "sys.exit(0)",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    class LiveModelRunner(local_model.BaseLocalModelRunner):
        runner_id = "live-e2e-model"

        def catalog(self, core_mod, runtime, key, manifest):
            return {
                "description": manifest.get("description") or "",
                "max_attempts": 2,
                "scoring": "val_acc",
                "missing": [],
            }

        def configuration(self, core_mod, runtime, payload, manifest):
            attempts = payload.get("max_attempts", 2)
            if not isinstance(attempts, int) or isinstance(attempts, bool) or attempts < 1:
                raise core_mod.LabError("LIVE_CONFIG", "max_attempts must be a positive integer")
            return {"max_attempts": attempts}

        def start(self, core_mod, ws_root, runtime, run_root, run_name, experiment, descriptor, manifest, payload):
            state_path = run_root / "state.json"
            argv = [sys.executable, str(worker_script), "--state", str(state_path)]
            if payload.get("resume"):
                argv.append("--resume")
            if payload.get("dry_run", True):
                return {
                    "success": True,
                    "dry_run": True,
                    "run_name": run_name,
                    "experiment": experiment,
                    "ready": True,
                    "commands": [{"step": "run", "display": " ".join(argv)}],
                    "missing": [],
                }
            core_mod.write_managed_json(
                run_root / "input" / local_model.MODEL_INPUT_FILENAME,
                {**descriptor, "experiment": experiment},
            )
            with core_mod.control_job_update():
                jobs = core_mod.read_jobs(ws_root)
                jobs["jobs"][run_name] = {
                    "run_name": run_name,
                    "run_root": str(run_root),
                    "experiment": experiment,
                    "kind": "model",
                    "runner": self.runner_id,
                    "host": True,
                    "status": "running",
                    "current_step": "run",
                    "started_at": core_mod.now_iso(),
                }
                core_mod.save_jobs(ws_root, jobs)
            core_mod.launch_pipeline(
                ws_root,
                run_name,
                [
                    {
                        "step": "run",
                        "argv": argv,
                        "log": str(run_root / "logs" / "model.log"),
                        "host": True,
                    }
                ],
            )
            return {
                "success": True,
                "dry_run": False,
                "run_name": run_name,
                "resumed": bool(payload.get("resume")),
                "job": core_mod.read_jobs(ws_root)["jobs"][run_name],
                "commands": [{"step": "run", "display": " ".join(argv)}],
            }

        def read_projection(self, core_mod, run_root):
            state = core_mod.read_managed_json(run_root / "state.json")
            if not isinstance(state, dict):
                return {}
            projection = {
                "run_id": f"live-{run_root.name}",
                "attempt_order": ["attempt-0"],
                "attempts": {"attempt-0": {"attempt_id": "attempt-0", "finished_at": "2026-01-01T00:00:00Z"}},
                "evaluations": [
                    {
                        "evaluation_id": "ev-0",
                        "split": "val",
                        "complete": True,
                        "metrics": {"val_acc": float(state["val_acc"])},
                    }
                ],
            }
            if state.get("stage") == "completed":
                projection["result"] = {"status": "completed", "val_acc": float(state["val_acc"])}
            return projection

        def overview_config(self, core_mod, ws_root, host, model_meta):
            return {"primary_metric": "val_acc"}

        def phase(self, core_mod, run_root, run_dir, status, archive, job, model_meta):
            state = core_mod.read_managed_json(run_root / "state.json")
            if isinstance(state, dict) and state.get("stage"):
                return {"label": str(state["stage"]), "stage": str(state["stage"])}
            return {}

        def can_resume(self, core_mod, archive, job, execution_status):
            return (job or {}).get("status") == "stopped"

    def poll_run(base_url, pred):
        deadline = time.monotonic() + 10.0
        last = None
        while time.monotonic() < deadline:
            code, payload = request(f"{base_url}/api/run?root={root}&name=live-run")
            last = (code, payload)
            if code == 200 and pred(payload):
                return payload
            time.sleep(0.05)
        raise AssertionError(f"Timed out waiting for run condition; last response: {last}")

    local_model.register_runner(LiveModelRunner())
    try:
        with serving(server) as base:
            code, boot = request(f"{base}/api/bootstrap?root={root}&refresh=1")
            assert code == 200 and boot["success"]
            model_item = next(row for row in boot["experiments"] if row["path"] == "model:live_model")
            assert model_item["optimization_objects"] == ["model"]

            code, preview = request(
                f"{base}/api/experiment",
                body={
                    "root": str(root),
                    "base": "model:live_model",
                    "name": "live-exp",
                    "optimization_object": "model",
                    "action": "preview-yaml",
                    "max_attempts": 3,
                },
            )
            assert code == 200 and preview["preview"] is True and "max_attempts: 3" in preview["content"]

            code, saved = request(
                f"{base}/api/experiment",
                body={
                    "root": str(root),
                    "base": "model:live_model",
                    "name": "live-exp",
                    "optimization_object": "model",
                    "max_attempts": 3,
                },
            )
            assert code == 200 and saved["path"] == "model:live-exp"

            code, dry = request(
                f"{base}/api/start",
                body={"root": str(root), "run_name": "live-run", "experiment": "model:live-exp", "dry_run": True},
            )
            assert code == 200 and dry["ready"] is True

            code, started = request(
                f"{base}/api/start",
                body={
                    "root": str(root),
                    "run_name": "live-run",
                    "experiment": "model:live-exp",
                    "dry_run": False,
                    "confirm": True,
                },
            )
            assert code == 200 and started["success"]
            running_detail = poll_run(
                base,
                lambda d: d.get("status") == "running" and (d.get("phase") or {}).get("stage") == "sft_round_1",
            )
            assert running_detail["metrics"]["val"] == {"val_acc": 0.42}

            code, stop_ack = request(f"{base}/api/stop", body={"root": str(root), "name": "live-run"})
            assert code == 200 and stop_ack["success"]
            stopped_detail = poll_run(base, lambda d: d.get("status") == "stopped")
            assert stopped_detail["model_resume"] is True
            assert stopped_detail["phase"]["stage"] == "paused"

            code, resumed = request(
                f"{base}/api/start",
                body={
                    "root": str(root),
                    "run_name": "live-run",
                    "experiment": "model:live-exp",
                    "dry_run": False,
                    "confirm": True,
                    "resume": True,
                },
            )
            assert code == 200 and resumed["resumed"] is True
            done_detail = poll_run(base, lambda d: d.get("status") == "completed")
            assert done_detail["model_resume"] is False
            assert done_detail["experiment_status"] == "finished"
            assert done_detail["result"]["val_acc"] == 0.88
            assert done_detail["phase"]["stage"] == "completed"
            assert done_detail["metrics"]["val"] == {"val_acc": 0.88}

            code, listed = request(f"{base}/api/runs?root={root}")
            assert code == 200 and listed["success"]
            row = next(item for item in listed["runs"] if item["name"] == "live-run")
            assert row["has_archive"] is True
    finally:
        local_model.unregister_runner("live-e2e-model")


def test_standalone_assistant_disabled_flag_and_sse_stream(root, monkeypatch):
    with serving(make_server(root, 0, agent_enabled=False)) as base:
        status, meta = request(base + "/api/meta")
        assert status == 200 and meta["capabilities"]["assistant"] is False
        post_status, post_body = request(
            base + "/api/experiment-assistant",
            body={"action": "plan", "prompt": "跑一轮 SearchQA"},
        )
        assert post_status == 400 and post_body["success"] is False

    import yaml

    exp = root / "examples/searchqa/recipe.yaml"
    exp.parent.mkdir(parents=True, exist_ok=True)
    exp.write_text(
        yaml.safe_dump(
            {
                "name": "searchqa-pilot",
                "target": {"kind": "agent", "backend": "liteagent"},
                "evaluation": {
                    "benchmark": {
                        "use": "searchqa",
                        "variant": "skillopt-hard-f1",
                        "config": {"counts": {"train": 8, "val": 4, "test": 4}},
                    }
                },
                "loop": {"max_attempts": 3, "budget": {"token_limit": 10000}},
            }
        ),
        encoding="utf-8",
    )

    for skill in ("corsi-experiment", "corsi-adapter"):
        folder = root / ".agents" / "skills" / skill
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "SKILL.md").write_text(skill, encoding="utf-8")

    first_chunk = threading.Event()
    next_chunk = threading.Event()
    finish = threading.Event()

    def fake_launcher(
        directory: Path,
        _port: int,
        *,
        action: str = "run",
        runtime: str = "",
        model: str = "",
        revision: int = 1,
        on_update=None,
    ) -> int:
        steps = [{"id": "s1", "kind": "tool", "label": "查询模板", "status": "done"}]
        on_update(dict(steps=steps, stream=dict(seq=1, text="规划中", reasoning="检查模板")))
        first_chunk.set()
        assert next_chunk.wait(15)
        on_update(dict(steps=steps, stream=dict(seq=2, text="规划中…", reasoning="检查模板", reply="规划完成")))
        assert finish.wait(15)
        (directory / "workspace/plan.json").write_text(
            json.dumps({"base": "examples/searchqa/recipe.yaml", "max_attempts": 1}),
            encoding="utf-8",
        )
        return 0

    server = make_server(root, 0, launcher=fake_launcher, agent_enabled=True)
    core = server.api.load_core()
    monkeypatch.setattr(core, "_check_yaml_schema", lambda *args, **kwargs: {})
    with serving(server) as base:
        status, created = request(
            f"{base}/api/experiment-assistant",
            body={"root": str(root), "action": "plan", "prompt": "跑一轮 SearchQA"},
        )
        assert status == 200 and created["success"] and created["id"]
        stream = f"{base}/api/experiment-assistant/stream?root={root}&id={created['id']}"
        poll = f"{base}/api/experiment-assistant?root={root}&id={created['id']}"
        try:
            assert first_chunk.wait(10)
            snapshot = request(poll + "&after_seq=0")[1]
            assert snapshot["stream"] == {"incremental": True, "seq": 1}
            assert any(row["payload"].get("delta") == "检查模板" for row in snapshot["conversation_events"])
            assert request(poll)[1]["stream"]["text"] == "规划中"
            cursor = snapshot["last_seq"]
            with build_opener(ProxyHandler({})).open(stream + f"&after_seq={cursor}", timeout=10) as response:

                def read_state():
                    assert response.readline() == b"event: state\n"
                    frame = json.loads(response.readline().removeprefix(b"data: "))
                    assert response.readline() == b"\n"
                    return frame

                assert read_state()["conversation_events"] == []
                next_chunk.set()
                delta = read_state()
                assert delta["last_seq"] == cursor + 1
                assert delta["conversation_events"][0]["payload"] == {"field": "text", "offset": 3, "delta": "…"}
                assert "规划中" not in str(delta) and "查询模板" not in str(delta)
                assert request(poll + f"&after_seq={cursor}")[1] == delta
                finish.set()
                assert response.readline() == b"event: done\n"
                done = json.loads(response.readline().removeprefix(b"data: "))
                assert done["conversation_events"][0]["seq"] == delta["last_seq"] + 1
        finally:
            next_chunk.set()
            finish.set()
        status, body = request(stream)
        assert status == 200
        text = body.decode("utf-8") if isinstance(body, bytes) else str(body)
        assert "event: done" in text and "查询模板" in text
        status, replay = request(stream + "&after_seq=1")
        assert status == 200
        frame = json.loads(replay.decode().split("data: ", 1)[1])
        assert "history" not in frame
        updates = frame["conversation_events"]
        assert [event["seq"] for event in updates] == list(range(2, frame["last_seq"] + 1))
        assert any(event["payload"].get("delta") == "规划中" for event in updates)
        assert any(event["kind"] == "tool_step" for event in updates)
        status, end = request(stream + f"&after_seq={frame['last_seq']}")
        assert status == 200 and json.loads(end.decode().split("data: ", 1)[1])["conversation_events"] == []


def test_control_card_before_first_question_requires_no_planner_and_can_continue(root, monkeypatch):
    calls = []

    def reply(directory, gateway_port, *, runtime, revision, **kwargs):
        calls.append((runtime, revision))
        (directory / "workspace/plan-v2.json").write_text('{"answer":"这次实验尚未完成。"}', encoding="utf-8")
        return 0

    server = make_server(root, 0)
    monkeypatch.setattr(server, "agent_launcher", reply)
    core = server.api.load_core()
    name = "control-first"
    job = dict(run_name=name, experiment="recipe.yaml", host=True, status="failed", started_at="first")
    core.save_jobs(server.root, {"jobs": {name: job}})
    archive = core.run_directory(server.root, name)
    (archive / "input").mkdir(parents=True)
    (archive / "input/recipe.yaml").write_text("target: {kind: agent, backend: codex}\n", encoding="utf-8")
    (archive / "run").mkdir()
    (archive / "run/archive.jsonl").touch()
    with serving(server) as url:
        endpoint = url + "/api/assistant/proposals"
        uid = job["experiment_uid"]
        code, view = request(endpoint, dict(action="resume", run_name=name, experiment_uid=uid))
        assert code == 200, view
        card = view["action_proposal"]
        assert card["requires_host_auth_ack"] and card["status"] == "pending" and not calls
        thread = view["id"]
        assert request(f"{endpoint}/{card['proposal_id']}/reject", dict(id=thread))[0] == 200
        assert core.read_jobs(server.root)["jobs"][name]["status"] == "failed" and not calls
        body = dict(action="plan", id=thread, revision=1, planner_runtime="liteagent", prompt="进展如何？")
        code, result = request(url + "/api/experiment-assistant", body)
        assert code == 200, result
        for _ in range(50):
            _, answer = request(url + "/api/experiment-assistant?id=" + thread)
            if answer["status"] != "planning":
                break
            time.sleep(0.1)
        assert calls == [("liteagent", 2)]
        assert answer["history"][-1]["text"] == "这次实验尚未完成。"
        assert answer["experiment_uid"] == uid and not answer.get("control_only")


def test_plain_conversation_needs_no_template_or_experiment(root, monkeypatch):
    def reply(directory, gateway_port, *, runtime, **kwargs):
        assert runtime == "liteagent"
        plan = directory / "workspace/plan.json"
        if plan.exists():
            plan = plan.with_name("plan-v2.json")
        plan.write_text('{"answer":"可先介绍评测方法。"}', encoding="utf-8")
        return 0

    server = make_server(root, 0)
    monkeypatch.setattr(server, "agent_launcher", reply)
    assistant = server.api.load_experiment_assistant()
    monkeypatch.setattr(assistant, "_catalog", lambda *args, **kwargs: {})
    with serving(server) as url:
        body = dict(action="plan", prompt="怎样评测？", planner_runtime="liteagent")
        code, first = request(url + "/api/experiment-assistant", body)
        assert code == 200, first
        for _ in range(50):
            _, answer = request(url + "/api/experiment-assistant?id=" + first["id"])
            if answer["status"] != "planning":
                break
            time.sleep(0.1)
        assert answer["history"][-1]["text"] == "可先介绍评测方法。"
        assert "action_proposal" not in answer
        profile = dict(id="local", name="Test", model="local-model", api_key="test", base_url="https://example.invalid")
        config = dict(revision="", profiles=[profile], default_id="local", roles={})
        assert request(url + "/api/settings", dict(model_config=config))[0] == 200
        followup = dict(action="plan", id=first["id"], revision=1, prompt="继续介绍。")
        code, rebound = request(url + "/api/experiment-assistant", followup)
        assert code == 200, rebound
        assert rebound["planner_profile"] == "local" and rebound["planner_model"] == "local-model"
        for _ in range(50):
            _, answer = request(url + "/api/experiment-assistant?id=" + first["id"])
            if answer["status"] != "planning":
                break
            time.sleep(0.1)
        assert answer["revision"] == 2 and answer["history"][-1]["text"] == "可先介绍评测方法。"
    with serving(make_server(root, 0)) as url:
        thread, = request(url + "/api/assistant/threads")[1]["threads"]
        assert thread["title"] == "怎样评测？" and thread["bound_experiment_id"] is None
        assert not frontend_archive(root).exists()
        assert not run_parent(root).exists() or not [
            p for p in run_parent(root).iterdir() if not p.name.startswith(".")
        ]


def test_official_history_reads_old_and_new_archives_without_mixing_local_runs(tmp_path, monkeypatch):
    from corsi.application.assistant_store import corsi_home, official_workspace

    monkeypatch.chdir(tmp_path)
    server = make_server(port=0)
    core = server.api.load_core()
    monkeypatch.setattr(core, "_container_index", lambda _root: {})
    official = official_workspace()
    old = official / "local_runs/old"
    current = corsi_home() / "runs/new"
    local = tmp_path / "local_runs/new"
    for folder, identifier in [(old, "old-case"), (current, "new-case"), (local, "local-project")]:
        run = RecordBuilder(folder / "run")
        run.fact("attempt_started", attempt_id="attempt-1")
        run.call(identifier)
    with serving(server) as url:
        code, listing = request(f"{url}/api/runs?root={official}")
        assert code == 200
        assert {Path(row["run_root"]) for row in listing["runs"]} == {old, current}
        # Open each archive in the same session.
        for project, name, identifier in [  # test-lint: allow-loop
            (official, "old", "old-case"),
            (official, "new", "new-case"),
            (tmp_path, "new", "local-project"),
        ]:
            code, record = request(f"{url}/api/run?root={project}&name={name}")
            assert code == 200
            assert [row["call_id"] for row in record["calls"]] == [identifier]
    assert not (current.parent / "old").exists()


def test_registered_run_list_is_read_only_and_keeps_same_names_separate(tmp_path, monkeypatch):
    from corsi.application.assistant_store import official_workspace, register_workspace

    first, second, private = (tmp_path / name for name in ("first", "second", "private"))
    for project in (first, second, private):
        run = RecordBuilder(project / "local_runs/demo/run")
        run.fact("attempt_started", attempt_id="attempt-1")
        run.call(project.name)
        (project / "local_runs/docs/run").mkdir(parents=True)
        (project / "local_runs/tmp/logs").mkdir(parents=True)
    monkeypatch.chdir(first)
    server = make_server(port=0)
    register_workspace(second)
    missing = tmp_path / "missing"
    register_workspace(missing)
    (second / "local_runs/other").symlink_to(private / "local_runs/demo", target_is_directory=True)
    (second / "local_runs/nested").mkdir()
    (second / "local_runs/nested/run").symlink_to(private / "local_runs/demo/run", target_is_directory=True)
    official = official_workspace()
    RecordBuilder(frontend_archive(official) / "demo/run").call("official")
    with serving(server) as url:
        # Compare both views before checking for writes.
        for mode in ("light=1", "summary=1"):  # test-lint: allow-loop
            code, payload = request(f"{url}/api/runs?root={official}&scope=registered&{mode}")
            assert code == 200, payload
            rows = payload["runs"]
            assert len(rows) == 3 and {row["name"] for row in rows} == {"demo"}
            assert {row["workspace_root"] for row in rows} == {str(first), str(second), str(official)}
            assert payload["unavailable"] == ["missing"]
            assert all(("summary" in row) == (mode == "summary=1") for row in rows)
        assert not (second / "local_runs/.rsi_lab").exists()
        assert not frontend_archive(second).exists()
        assert not missing.exists()
        assert request(f"{url}/api/runs?root={private}&scope=registered")[0] == 400
        # Switch roots on the same server.
        for project in (first, second, official):  # test-lint: allow-loop
            code, payload = request(f"{url}/api/run?root={project}&name=demo")
            assert code == 200 and [call["call_id"] for call in payload["calls"]] == [project.name]
    with serving(make_server(first, 0)) as url:
        code, payload = request(f"{url}/api/runs?root={first}&scope=registered")
        assert code == 200 and "projects" not in payload
        assert all(Path(row["run_root"]).is_relative_to(first) for row in payload["runs"])


def test_official_workspace_previews_checkout_templates_without_sharing_project_files(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    server = make_server(port=0)
    core = server.api.load_core()
    recipe = "examples/searchqa/recipe.yaml"
    with serving(server) as url:
        projects = request(url + "/api/assistant/threads")[1]["projects"]
        official = Path(next(item["workspace_root"] for item in projects if item["name"] == "官方案例"))
        assert not (official / "examples").exists()
        assert core._config_path(official, recipe) == PROJECT / recipe
        with pytest.raises(core.LabError):
            core._config_path(tmp_path, recipe)
        with pytest.raises(core.LabError):
            core._config_path(official, "examples/searchqa/smoke_data.jsonl")
        code, catalog = request(f"{url}/api/bootstrap?root={official}", timeout=40)
        assert code == 200
        row = next(item for item in catalog["experiments"] if item["path"] == recipe)
        assert not row["error"] and row["origin"] == "example" and row["max_attempts"] > 0
        assert row["preflight"]["needs_connection"]
        monkeypatch.setenv("OPENAI_API_KEY", "unused")
        monkeypatch.setenv("MODEL_NAME", "ambient-model")
        monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:1")
        (tmp_path / ".env").write_text("OPENAI_API_KEY=unused")
        blocked = dict(root=str(official), experiment=recipe, run_name="no-connection", dry_run=False, confirm=True)
        code, failure = request(url + "/api/start", blocked)
        assert code == 400 and failure["code"] == "MODEL_REQUIRED", failure
        assert not (frontend_archive(official) / "no-connection").exists()
        profile = dict(id="shared", name="Shared", model="m", api_key="dummy-only", base_url="https://example.org")
        config = dict(revision="", profiles=[profile], default_id="shared", roles={})
        assert request(url + "/api/settings", {"model_config": config})[0] == 200
        payload = dict(root=str(official), action="plan", planner_runtime="liteagent", template_path=recipe, prompt="预览")
        code, review = request(url + "/api/experiment-assistant", payload, timeout=40)
        assert code == 200 and review["action_proposal"]["status"] == "pending", review
        assert review["summary"]["template"] == recipe
        assert (core.lab_state_dir(official) / "experiment-assistant" / review["id"] / "draft.yaml").is_file()
        assert not (core.lab_state_dir(tmp_path) / "experiment-assistant").exists()
        assert not (official / "examples").exists()


def test_global_connections_and_thread_scope_survive_restart(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from corsi.application.assistant_store import corsi_home

    root = tmp_path / "first"
    legacy = root / "local_runs/.rsi_lab/model-connections/connections.json"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("legacy-only", encoding="utf-8")
    other = tmp_path / "other"
    other.mkdir()
    base_recipe = "examples/searchqa/recipe.yaml"
    (root / base_recipe).parent.mkdir(parents=True)
    shutil.copyfile(PROJECT / base_recipe, root / base_recipe)
    for name in ("corsi-experiment", "corsi-adapter"):
        relative = ".agents/skills/" + name
        shutil.copytree(PROJECT / relative, root / relative)
    server = make_server(root, 0)
    with serving(server) as url:
        assert not request(url + "/api/bootstrap?light=1")[1]["model_config"]["profiles"]
        profile = dict(id="shared", name="Shared", model="m", api_key="dummy-only", base_url="https://example.org")
        config = dict(revision="", profiles=[profile], default_id="shared", roles={})
        code, saved = request(url + "/api/settings", {"model_config": config})
        assert code == 200 and "dummy-only" not in json.dumps(saved)
        assert (corsi_home() / "config/connections.json").stat().st_mode & 0o777 == 0o600
        ids = []
        discover = Mock(wraps=server.registry.planners)
        monkeypatch.setattr(server.registry, "planners", discover)
        # Persist both conversations across one restart.
        for prompt in ("首次规划", "第二次规划"):  # test-lint: allow-loop
            code, result = request(url + "/api/experiment-assistant", dict(
                action="plan", planner_runtime="liteagent", template_path=base_recipe, prompt=prompt,
            ))
            assert code == 200, result
            ids.append(result["id"])
            assert discover.call_count == len(ids)
        switch = dict(id=ids[1], revision=1, planner_runtime="codex")
        assert request(url + "/api/assistant/switch", switch)[0] == 400
        real_which = shutil.which
        monkeypatch.setattr(shutil, "which", lambda exe: "/bin/true" if exe == "codex-acp" else real_which(exe))
        connect = dict(action="connect", id="codex", revision="")
        assert request(url + "/api/harnesses", connect)[0] == 200
        code, switched = request(url + "/api/assistant/switch", switch)
        assert code == 200 and switched["id"] == ids[1], switched
        assert switched["history"][-1]["role"] == "harness_switched"
        assert switched["action_proposal"] == result["action_proposal"]
        assert request(url + "/api/assistant/switch", switch)[0] == 400
        directory = root / "local_runs/.rsi_lab/experiment-assistant" / ids[1]
        brief = json.loads((directory / "status.json").read_text(encoding="utf-8"))["handoff"]
        assert brief["recent"][0]["text"] == "第二次规划"
        assert brief["proposal"]["status"] == "pending"
        assert "dummy-only" not in json.dumps(brief)
    assert legacy.read_text(encoding="utf-8") == "legacy-only"
    monkeypatch.chdir(other)
    with serving(make_server(port=0)) as url:
        initial = request(url + "/api/bootstrap?light=1")[1]
        assert initial["model_config"] == saved["model_config"]
        listed = request(url + "/api/assistant/threads")[1]
        assert [thread["thread_id"] for thread in listed["threads"]] == ids[::-1]
        assert listed["threads"][0]["active_harness_id"] == "codex"
        updates = request(f"{url}/api/assistant/events?root={root}&id={ids[1]}&after_seq=4")[1]
        assert [e["kind"] for e in updates["events"]] == ["harness_switched"]
        assert {p["name"] for p in listed["projects"]} == {"官方案例", root.name, other.name}
        assert request(f"{url}/api/assistant/events?id={ids[0]}")[0] == 400
        endpoint = f"{url}/api/assistant/events?root={root}&id={ids[0]}"
        history = request(endpoint)[1]["events"]
        assert [event["seq"] for event in history] == [1, 2, 3, 4]
        assert history[-2]["kind"] == "draft_updated"
        assert history[-1]["kind"] == "action_proposal"
        assert history[-1]["payload"]["status"] == "pending"
        assert request(endpoint + "&after_seq=1")[1]["events"] == history[1:]
        assert "dummy-only" not in json.dumps(history)
        proposal = history[-1]["payload"]["proposal_id"]
        decision = f"{url}/api/assistant/proposals/{proposal}"
        body = dict(root=str(root), id=ids[0])
        assert request(decision + "/approve", dict(body, id=ids[1]))[0] == 400
        assert request(decision + "/approve?confirm=true", body)[0] == 400
        assert request(decision + "/reject", body)[1]["action_proposal"]["status"] == "rejected"
        assert request(decision + "/approve", body)[0] == 400
        resolution = request(endpoint + "&after_seq=4")[1]["events"]
        assert len(resolution) == 1 and resolution[0]["payload"]["status"] == "rejected"
        assert request(f"{url}/api/bootstrap?root={root.parent}")[0] == 400
        archive = root / "local_runs/keep/run/archive.jsonl"
        archive.parent.mkdir(parents=True)
        archive.write_bytes(b"existing experiment")
        assert request(url + "/api/assistant/threads/delete", dict(root=str(root), id=ids[0]))[0] == 200
        assert request(endpoint)[0] == 400
        assert archive.read_bytes() == b"existing experiment"
        shutil.rmtree(root / "local_runs/.rsi_lab/experiment-assistant")
        restored = request(f"{url}/api/experiment-assistant?root={root}&id={ids[1]}")[1]
        assert restored["history"][0]["text"] == "第二次规划"
        assert restored["status"] == "archived" and not restored["can_revise"]
    with serving(make_server(other, 0)) as url:
        assert request(url + "/api/assistant/threads")[1]["threads"] == []
        assert request(f"{url}/api/assistant/threads?root={root}")[0] == 400


def _fail_first_evaluation(monkeypatch):
    # Fail once after initialization is durable, before any terminal report.
    core = load_api().load_core()
    start_step = core._start_step
    fault = """
from corsi.kernel.runtime import Kernel
from corsi.cli import main
def fail(*args, **kwargs):
    raise OSError('simulated interruption before evaluation')
Kernel._evaluate = fail
raise SystemExit(main())
"""

    def fail_first_evaluation(name, argv, log, **kwargs):
        if argv[1:4] == ["-m", "corsi", "evaluate"]:
            monkeypatch.setattr(core, "_start_step", start_step)
            argv = [argv[0], "-c", fault, *argv[3:]]
        return start_step(name, argv, log, **kwargs)

    monkeypatch.setattr(core, "_start_step", fail_first_evaluation)


@pytest.mark.parametrize("scenario", ["completed", "interrupted", "resumable", "official"])
def test_assistant_approves_local_evaluation_and_reopens_archive(tmp_path, monkeypatch, scenario):
    """Drive Lab, LiteAgent, the CLI pipeline and archive projection with only local data."""
    from corsi.application.assistant_store import corsi_home, official_workspace
    from tests.support.liteagent_http import provider
    from tests.unit_tests.run.user_qa_fixtures import configure_provider, make_config

    official = scenario == "official"
    root = official_workspace() if official else tmp_path / "workspace"
    root.mkdir(parents=True)
    archive_root = run_parent(root)
    if official:
        assert archive_root.is_relative_to(corsi_home() / "runs")
    else:
        assert archive_root == root / "local_runs"
    interrupt = scenario == "interrupted"
    if scenario == "resumable":
        _fail_first_evaluation(monkeypatch)
    example = (
        "Answer the question using the supplied context. Return only the short answer.\n\n"
        "Context:\nThere are 42 items in the box.\n\nQuestion:\nHow many items are in the box?"
    )
    records = {"test": [dict(id="local-case", input=example, answers=["42"])]}
    make_config(root, "searchqa", "skillopt_hard_f1", records).rename(root / "recipe.yaml")
    evaluating, release = threading.Event(), threading.Event()
    for skill in ("corsi-experiment", "corsi-adapter"):
        relative = ".agents/skills/" + skill
        shutil.copytree(PROJECT / relative, root / relative)

    def respond(response):
        tools = {
            1: ("submit_plan", dict(revision=1, plan=dict(base="recipe.yaml", max_attempts=0))),
            3: ("propose_control", dict(revision=2, action="start")),
            5: ("inspect_run", dict(revision=4, section="logs" if interrupt else "metrics")),
        }
        choice = response["choices"][0]
        index = len(calls)
        if index in tools:
            name, arguments = tools[index]
            function = dict(name=name, arguments=json.dumps(arguments))
            choice["message"] = dict(
                role="assistant", tool_calls=[dict(id=f"call-{index}", type="function", function=function)]
            )
            choice["finish_reason"] = "tool_calls"
        elif index == 2:
            choice["message"]["content"] = "已生成单题评测草稿。"
        elif index == 4 and interrupt:
            evaluating.set()
            release.wait(30)
        elif index == 6:
            choice["message"]["content"] = "已查阅评测归档。"
        elif index == 7:
            choice["message"]["content"] = "独立分析完成。"

    def control(url, job, action):
        code, result = request(url + "/api/assistant/proposals", dict(id=job, revision=2, action=action))
        assert code == 200, result
        proposal = result["action_proposal"]
        assert proposal["action"] == "run_" + action and proposal["status"] == "pending"
        endpoint = f"{url}/api/assistant/proposals/{proposal['proposal_id']}/approve"
        code, result = request(endpoint, dict(id=job), timeout=40)
        assert code == 200, result
        assert result["action_proposal"]["status"] == "executed"
        assert request(endpoint, dict(id=job))[1]["action_proposal"] == result["action_proposal"]

    def wait_reply(url, status):
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            code, reply = request(url + status)
            assert code == 200, reply
            if reply["status"] != "planning":
                return reply
            time.sleep(0.2)
        pytest.fail("Lab did not finish the planning turn")

    def wait_run(url, run):
        deadline = time.monotonic() + 75
        while time.monotonic() < deadline:
            code, detail = request(url + run)
            assert code == 200, detail
            if detail.get("status") not in ("running", "starting", "preparing", "stopping"):
                return detail
            time.sleep(0.3)
        pytest.fail("Lab did not finish the run")

    with provider(transform=respond) as (model, calls):
        configure_provider(monkeypatch, model, tmp_path)
        monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:1")
        monkeypatch.setenv("MODEL_NAME", "unintended-model")
        profile = dict(
            id="local", name="Test", model=model["model_name"], api_key=model["api_key"], base_url=model["base_url"]
        )
        with serving(make_server(root, 0)) as url:
            reviewer = dict(profile, id="reviewer", name="Reviewer", model="local-review")
            config = dict(revision="", profiles=[profile, reviewer], default_id="local", roles={})
            assert request(url + "/api/settings", dict(model_config=config))[0] == 200
            code, planned = request(
                url + "/api/experiment-assistant",
                dict(
                    action="plan",
                    planner_runtime="liteagent",
                    prompt="请仅评测本地 SearchQA 样例",
                ),
                timeout=40,
            )
            assert code == 200, planned
            job = planned["id"]
            status = f"/api/experiment-assistant?id={job}"
            review = wait_reply(url, status)
            assert review["status"] == "review", review["message"]
            card = review["action_proposal"]
            assert card["status"] == "pending" and card["action"] == "run_start"
            assert not (archive_root / card["experiment_id"]).exists()
            thread = request(url + "/api/assistant/threads")[1]["threads"][0]
            assert thread["bound_experiment_id"] is None and thread["latest_run_dir"] is None
            assert job[:16] not in card["experiment_id"]
            assert len(calls) == 2 and calls[0]["stream"]
            assert json.loads(calls[1]["messages"][-1]["content"])["submitted"]
            assert review["history"][-1]["steps"]
            first_card = card
        with serving(make_server(root, 0)) as url:
            assert request(url + status)[1]["action_proposal"] == first_card
            code, _ = request(
                url + "/api/experiment-assistant",
                dict(id=job, action="plan", revision=1, prompt="请发起启动申请"),
                timeout=40,
            )
            assert code == 200
            proposal = wait_reply(url, status)
            card = proposal["action_proposal"]
            assert card["proposal_id"] != first_card["proposal_id"], proposal["message"]
            assert len(calls) == 3
            assert calls[2]["messages"][1]["content"] == "请仅评测本地 SearchQA 样例"
            assert "请仅评测本地" not in calls[2]["messages"][-1]["content"]
            assert not (archive_root / card["experiment_id"]).exists()
            stale = f"{url}/api/assistant/proposals/{first_card['proposal_id']}/approve"
            assert request(stale, dict(id=job))[0] == 400
            restored = request(url + status)[1]
            assert restored["action_proposal"] == card
            approve = f"{url}/api/assistant/proposals/{card['proposal_id']}/approve"
            code, started = request(approve, dict(id=job), timeout=40)
            assert code == 200, started
            assert request(approve, dict(id=job))[1]["run_name"] == started["run_name"]
            name = started["run_name"]
            run = f"/api/run?name={name}"
            if interrupt:
                try:
                    assert evaluating.wait(60)
                    control(url, job, "stop")
                finally:
                    release.set()
            if scenario == "resumable":
                detail = wait_run(url, run)
                assert detail["status"] == "failed", detail.get("status")
                assert detail["resume_available"], detail.get("recovery")
                assert len(calls) == 3
                control(url, job, "resume")
            detail = wait_run(url, run)
            outcome = "stopped" if interrupt else "completed"
            assert detail.get("status") == outcome, detail.get("error") or detail.get("status")
            assert not detail["resume_available"]
            # Both controls must reject the same terminal job.
            for action in ("resume", "stop"):  # test-lint: allow-loop
                code, result = request(url + "/api/assistant/proposals", dict(id=job, revision=2, action=action))
                assert code == 400, result
            report = archive_root / name / "experiment/reports/report.json"
            assert (archive_root / name / "experiment/run/archive.jsonl").is_file()
            if official:
                assert not (root / "local_runs" / name).exists()
            else:
                assert (root / "local_runs" / name).is_dir()
                assert not (corsi_home() / "runs/.hosts").exists()
            snapshot = json.loads(report.read_text(encoding="utf-8"))
            if interrupt:
                assert detail["recovery"]["code"] == "evaluation_incomplete"
                assert snapshot["reason"] == "evaluation_incomplete"
                code, blocked = request(url + "/api/resume", dict(name=name, dry_run=True))
                assert code == 400 and blocked["code"] == "RESUME_BLOCKED", blocked
            else:
                assert snapshot["evaluations"][0]["metrics"]["f1"] == 1
            assert len(calls) == 4
        with serving(make_server(root, 0)) as url:
            assert request(url + status)[1]["action_proposal"]["status"] == "executed"
            threads = request(url + "/api/assistant/threads")[1]["threads"]
            thread = next(item for item in threads if item["thread_id"] == job)
            assert thread["workspace_root"] == str(root)
            assert thread["latest_run_dir"] == str(archive_root / name)
            assert request(url + run + "&conversation=1")[1]["conversation"]["id"] == job
            assert request(url + run)[1]["status"] == outcome
            code, switch = request(
                url + "/api/assistant/switch",
                dict(
                    id=job,
                    revision=2,
                    planner_runtime="liteagent",
                    planner_profile="reviewer",
                ),
            )
            assert code == 200 and switch["run_name"] == name
            assert switch["history"][-1]["role"] == "harness_switched"
            code, _ = request(
                url + "/api/experiment-assistant", dict(id=job, action="plan", revision=3, prompt="查看评测记录")
            )
            assert code == 200
            answer = wait_reply(url, status)
            assert answer["history"][-1]["text"] == "已查阅评测归档。"
            assert len(calls) == 6
            assert calls[4]["model"] == "local-review"
            prompt = calls[4]["messages"][-1]["content"]
            assert "交接摘要" in prompt and name in prompt and outcome in prompt
            assert prompt.count("请仅评测本地 SearchQA 样例") == 1
            assert model["api_key"] not in prompt
            facts = json.loads(calls[5]["messages"][-1]["content"])
            assert facts["status"] == outcome
            assert facts["dataset"]["split_counts"]["test"] == 1
            assert "dataset.split_counts" in prompt
            if interrupt:
                assert facts["report"]["reason"] == "evaluation_incomplete", facts
                assert facts["recovery"]["code"] == "evaluation_incomplete"
                assert "新建实验" in facts["recovery"]["message"] and model["api_key"] not in str(facts)
            else:
                assert facts["metrics"]["test"]["f1"] == 1
            if official:
                payload = dict(action="plan", prompt="独立分析这次实验", run_name=name, planner_runtime="liteagent")
                # Rejected attempts must leave the original conversation intact.
                for invalid in (dict(id=job), dict(run_name="missing"), dict(run_name="../other")):  # test-lint: allow-loop
                    assert request(url + "/api/experiment-assistant", {**payload, **invalid})[0] == 400
                code, second = request(url + "/api/experiment-assistant", payload)
                assert code == 200 and second["id"] != job, second
                other = wait_reply(url, "/api/experiment-assistant?id=" + second["id"])
                assert other["run_name"] == name and other["history"][-1]["text"] == "独立分析完成。", other
                assert len(other["history"]) == 2 and "action_proposal" not in other
                assert "请仅评测本地" not in calls[6]["messages"][-1]["content"]
                listed = request(url + "/api/assistant/threads")[1]["threads"]
                assert [t["bound_experiment_id"] for t in listed] == [name, name]
                assert request(url + run + "&conversation=1")[1]["conversation"]["id"] == second["id"]
            assert request(url + "/api/assistant/threads/delete", dict(id=job))[0] == 200
            assert report.is_file() and request(url + run)[1]["status"] == outcome
        if official:
            with serving(make_server(root, 0)) as url:
                assert request(url + run + "&conversation=1")[1]["conversation"]["id"] == second["id"]
                assert request(url + "/api/assistant/threads/delete", dict(id=second["id"]))[0] == 200
                assert request(url + run + "&conversation=1")[1]["conversation"] is None
                assert report.is_file()


@pytest.mark.parametrize("control", ["stop", "resume"])
def test_external_mcp_stdio_proposes_and_lab_alone_dispatches(tmp_path, monkeypatch, control):
    """Exercise the IDE stdio boundary and a fresh standalone Lab with no shared Python objects."""
    import asyncio
    import os

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    from tests.support.liteagent_http import provider
    from tests.unit_tests.run.user_qa_fixtures import configure_provider

    root = tmp_path / "project"
    root.mkdir()
    shutil.copyfile(PROJECT / "examples/hello_world/recipe.yaml", root / "source.yaml")
    run = run_parent(root) / "ide-test"
    evaluating, release = threading.Event(), threading.Event()

    if control == "resume":
        _fail_first_evaluation(monkeypatch)

    def respond(response):
        if control == "stop":
            evaluating.set()
            release.wait(40)

    async def call(tool, **params):
        server = StdioServerParameters(
            command=sys.executable,
            args=["-m", "corsi.mcp", "--workspace-root", str(root)],
            env={"CORSI_HOME": os.environ["CORSI_HOME"]},
        )
        async with stdio_client(server) as streams, ClientSession(*streams) as client:
            await client.initialize()
            tools = {item.name: item for item in (await client.list_tools()).tools}
            assert not any("approve" in name or "reject" in name for name in tools)
            for name in ("run_prepare", "run_start", "run_stop", "run_resume"):
                assert "confirmed" not in tools[name].inputSchema["properties"]
            if tool != "run_status":
                forged = await client.call_tool(tool, dict(params, confirmed=True, host_auth_ack=True))
                assert forged.isError
            response = await client.call_tool(tool, params)
            assert not response.isError, response.content
            return response.structuredContent

    def approve(url, pending):
        endpoint = f"{url}/api/assistant/proposals/{pending['proposal_id']}/approve"
        for _ in range(2):
            code, result = request(endpoint, dict(id=pending["run_id"]), timeout=40)
            assert code == 200, result
            assert result["action_proposal"]["status"] == "executed"

    with provider(transform=respond) as (model, calls):
        configure_provider(monkeypatch, model, tmp_path)
        with serving(make_server(root, 0)) as url:
            profile = dict(
                id="local", name="Test", model=model["model_name"], api_key=model["api_key"], base_url=model["base_url"]
            )
            config = dict(revision="", profiles=[profile], default_id="local", roles={})
            assert request(url + "/api/settings", dict(model_config=config))[0] == 200
            proposal = asyncio.run(call("run_start", path="source.yaml", destination="ide-test", offline=True))
            assert proposal["status"] == "pending" and not run.exists()
            thread = proposal["run_id"]
            threads = request(url + "/api/assistant/threads")[1]["threads"]
            assert any(row["thread_id"] == thread for row in threads)
            code, review = request(url + "/api/experiment-assistant?id=" + thread)
            assert code == 200 and review["action_proposal"]["proposal_id"] == proposal["proposal_id"]
            assert not run.exists() and not calls
            try:
                approve(url, proposal)
                if control == "stop":
                    assert evaluating.wait(40), (run / "logs/lab-prepare.log").read_text()[-400:]
                    before, after = "running", "stopped"
                else:
                    before, after = "failed", "completed"
                    deadline = time.monotonic() + 40
                    while time.monotonic() < deadline:
                        if request(url + "/api/run?name=ide-test")[1]["status"] == before:
                            break
                        time.sleep(0.2)
                    assert not calls
                action = "run_" + control
                pending = asyncio.run(call(action, run_id=thread))
                assert pending["status"] == "pending" and pending["action"] == action
                assert request(url + "/api/run?name=ide-test")[1]["status"] == before
                if control == "resume":
                    # A prepared Agent must never switch to the workspace runner on resume.
                    managed = root / "local_runs/.rsi_lab/configs/mcp" / f"{thread}.yaml"
                    managed.write_text("target: {kind: workspace}\n", encoding="utf-8")
                approve(url, pending)
            finally:
                release.set()
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                if request(url + "/api/run?name=ide-test")[1]["status"] == after:
                    break
                time.sleep(0.2)
            status = asyncio.run(call("run_status", run_id=thread))
            assert status["status"] == after and status["proposal_status"] == "executed", status
            assert len(calls) == 1 and model["api_key"] not in str(status)
            assert (run / "experiment/run/archive.jsonl").is_file()
            assert not (run / "mcp-run.json").exists()


def test_external_mcp_retry_checks_compiled_plan_and_published_bytes(tmp_path, monkeypatch):
    from corsi.mcp import CorsiMcpService

    shutil.copyfile(PROJECT / "examples/hello_world/recipe.yaml", tmp_path / "source.yaml")
    service = CorsiMcpService(workspace_root=tmp_path)
    pending = service.run_start("source.yaml", "retry")
    thread = pending["run_id"]
    server = make_server(tmp_path, 0)
    core = server.api.load_core()
    path = core.lab_state_dir(tmp_path) / "experiment-assistant" / thread / "status.json"
    original = core.read_managed_json(path)
    config = tmp_path / original["experiment"]
    calls = []

    def fail_preflight(root, payload, **kwargs):
        calls.append(payload["run_name"])
        raise ValueError("preflight failed")

    monkeypatch.setattr(core, "_start_run", fail_preflight)
    with serving(server) as url:
        proposals = url + "/api/assistant/proposals"

        def retry():
            code, response = request(proposals, dict(id=thread, action="start", revision=1))
            assert code == 200, response
            identifier = response["action_proposal"]["proposal_id"]
            assert identifier != pending["proposal_id"]
            code, result = request(f"{proposals}/{identifier}/approve", dict(id=thread))
            assert code == 400, result
            return result["error"]

        endpoint = f"{proposals}/{pending['proposal_id']}/approve"
        assert "preflight failed" in request(endpoint, dict(id=thread))[1]["error"]
        assert request(endpoint, dict(id=thread))[0] == 400
        assert calls == ["retry"] and config.is_file()
        assert "preflight failed" in retry()
        assert calls == ["retry", "retry"]
        altered = dict(original, summary=dict(original["summary"], max_attempts=123456))
        core.write_managed_json(path, altered)
        assert "计划已变化" in retry()
        core.write_managed_json(path, original)
        config.write_text("changed", encoding="utf-8")
        assert "配置文件已变化" in retry()
        assert config.read_text() == "changed" and calls == ["retry", "retry"]


def test_external_mcp_workspace_recipe_keeps_relative_inputs_and_frozen_archive(tmp_path):
    import yaml

    from corsi.mcp import CorsiMcpService
    from tests.support.recipe import make_config

    root = tmp_path / "project"
    root.mkdir()
    source = root / "source.yaml"
    source.write_text(yaml.safe_dump(make_config(root)), encoding="utf-8")
    service = CorsiMcpService(workspace_root=root)
    first = service.run_start("source.yaml", "workspace")
    run = run_parent(root) / "workspace"
    assert not run.exists() and not (root / "prepare.log").exists()
    with serving(make_server(root, 0)) as url:
        source.write_text(source.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
        endpoint = f"{url}/api/assistant/proposals/{first['proposal_id']}/approve"
        assert request(endpoint, dict(id=first["run_id"]))[0] == 400
        assert service.run_status(first["run_id"])["status"] == "superseded"
        assert not run.exists()
        second = service.run_start("source.yaml", "workspace")
        endpoint = f"{url}/api/assistant/proposals/{second['proposal_id']}/approve"
        code, approved = request(endpoint, dict(id=second["run_id"]), timeout=30)
        assert code == 200, approved
        # This fixture runs a full prepare, evolution and final evaluation in separate processes.
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            status = service.run_status(second["run_id"])
            if status["status"] != "running":
                break
            time.sleep(0.2)
        assert status["status"] == "completed", status
        assert len((root / "prepare.log").read_text().splitlines()) == 1
        assert (run / "run/archive.jsonl").is_file()
        detail = request(url + "/api/run?name=workspace&conversation=1")[1]
        assert detail["conversation"]["id"] == second["run_id"]
        assert not detail["resume_available"]
        assert request(url + "/api/delete", dict(name="workspace", confirm=True))[0] == 200
        with pytest.raises(ValueError, match="原实验已移除"):
            service.run_status(second["run_id"])


def test_external_mcp_host_billing_requires_explicit_web_ack(tmp_path):
    from corsi.mcp import CorsiMcpService

    root = tmp_path / "project"
    root.mkdir()
    example = (PROJECT / "examples/hello_world/recipe.yaml").read_text(encoding="utf-8")
    (root / "recipe.yaml").write_text(example.replace("backend: liteagent", "backend: codex"), encoding="utf-8")
    service = CorsiMcpService(workspace_root=root)
    pending = service.run_start("recipe.yaml", "host-cli")
    assert pending["requires_host_auth_ack"]
    with serving(make_server(root, 0)) as url:
        route = f"{url}/api/assistant/proposals/{pending['proposal_id']}"
        # Only the final approval may consume this proposal.
        for ack in (False, "true", 1):  # test-lint: allow-loop
            code, blocked = request(route + "/approve", dict(id=pending["run_id"], host_auth_ack=ack))
            assert code == 400 and "计费" in blocked["error"]
        assert service.run_status(pending["run_id"])["proposal_status"] == "pending"
        assert request(route + "/reject", dict(id=pending["run_id"]))[0] == 200
        assert service.run_status(pending["run_id"])["proposal_status"] == "rejected"
        assert request(route + "/approve", dict(id=pending["run_id"], host_auth_ack=True))[0] == 400
    assert not (root / "local_runs/host-cli").exists()
