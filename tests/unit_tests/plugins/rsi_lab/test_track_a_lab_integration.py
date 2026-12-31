# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Integration tests for Track A v2 wiring inside Lab core, Lab API, and CLI."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from corsi.cli.main import main as cli_main
from corsi.contracts.run_lease import RunOwnerLease
from corsi.lab.tools import rsi_lab_api
from corsi.substrate.process.process_scope import get_proc_start_token, verify_process_identity

pytestmark = pytest.mark.unit


@pytest.fixture
def lab_core(monkeypatch):
    root = Path(__file__).resolve().parents[4]
    spec = importlib.util.spec_from_file_location("track_a_lab_core", root / "plugins/rsi-lab/tools/rsi_lab_core.py")
    core = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, core)
    spec.loader.exec_module(core)
    monkeypatch.setattr(core, "_artifact_runtime_roots", lambda _root: ([root], []))
    return core, root


def _spawn_lock_holder(run_dir: Path, ready_file: Path) -> subprocess.Popen:
    script = textwrap.dedent(
        """
        import json, os, signal, socket, sys, time
        from datetime import UTC, datetime
        from pathlib import Path
        from corsi.substrate.process.process_scope import get_proc_start_token
        from filelock import lock_descriptor

        run_dir = Path(sys.argv[1])
        ready_file = Path(sys.argv[2])
        run_dir.mkdir(parents=True, exist_ok=True)
        handle = (run_dir / "run.lock").open("a+b")
        assert lock_descriptor(handle.fileno(), blocking=False)
        pid = os.getpid()
        token = get_proc_start_token(pid) or f"pid:{pid}"
        lease = {
            "schema_version": 1,
            "pid": pid,
            "pgid": os.getpgrp(),
            "proc_start_token": token,
            "entry_source": "lab",
            "execution_mode": "os_light",
            "started_at": datetime.now(UTC).isoformat(),
            "run_id": "test-run-id",
            "hostname": socket.gethostname(),
        }
        (run_dir / "run-owner.json").write_text(json.dumps(lease), encoding="utf-8")
        ready_file.write_text("ready", encoding="utf-8")
        def _stop(_sig, _frame):
            handle.close()
            sys.exit(0)
        signal.signal(signal.SIGTERM, _stop)
        while True:
            time.sleep(0.1)
        """
    )
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[4]))
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(run_dir), str(ready_file)],
        env=env,
        start_new_session=True,
    )
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and not ready_file.exists():
        if proc.poll() is not None:
            raise AssertionError(f"Lock holder exited early with code {proc.returncode}")
        time.sleep(0.05)
    assert ready_file.exists(), "Lock holder did not become ready"
    return proc


def test_execution_state_recovers_detached_host_run_and_stops_without_handle(lab_core, tmp_path):
    core, _ = lab_core
    run_name = "detached-host-exp"
    run_root = core.local_runs_dir(tmp_path) / run_name
    run_dir = run_root / "run"
    ready = tmp_path / "ready"
    proc = _spawn_lock_holder(run_dir, ready)
    try:
        job = {
            "run_name": run_name,
            "run_root": str(run_root),
            "host": True,
            "execution_mode": "os_light",
            "status": "running",
        }
        core.save_jobs(tmp_path, {"jobs": {run_name: job}})
        core._PROCESSES.pop((tmp_path, run_name), None)

        state = core.execution_state(tmp_path, run_name, job)
        assert state["status"] == "running"
        assert state["source"] == "lease"
        assert state["lock_held"] is True
        if get_proc_start_token(proc.pid) is not None:
            assert state["can_stop"] is True

            result = core.stop_run(tmp_path, run_name)
            assert result["status"] == "stopping"
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline and proc.poll() is None:
                time.sleep(0.05)
            assert proc.wait(timeout=2) is not None
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                stored = core.read_jobs(tmp_path)["jobs"].get(run_name) or {}
                if stored.get("status") == "stopped":
                    break
                time.sleep(0.05)
            assert (core.read_jobs(tmp_path)["jobs"].get(run_name) or {}).get("status") == "stopped"
            after = core.execution_state(tmp_path, run_name, core.read_jobs(tmp_path)["jobs"][run_name])
            assert after["status"] == "stopped"
            assert after["lock_held"] is False
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)


def test_prepare_phase_pre_lock_restart_converges_to_failed_retryable(lab_core, tmp_path):
    core, _ = lab_core
    run_name = "prepare-interrupted"
    run_root = core.local_runs_dir(tmp_path) / run_name
    run_root.mkdir(parents=True)
    job = {
        "run_name": run_name,
        "run_root": str(run_root),
        "host": True,
        "host_pid": 99999999,
        "host_proc_start_token": "linux:dead",
        "status": "running",
    }
    state = core.execution_state(tmp_path, run_name, job)
    assert state["status"] == "failed"
    assert state["retryable"] is True
    assert state["status"] != "unknown"
    from corsi.application.assistant_recipes import _facts

    core.save_jobs(tmp_path, {"jobs": {run_name: job}})
    assert _facts(tmp_path, run_name)["status"] == state["status"]
    # A child exiting during a step handoff does not mean the whole pipeline failed.
    with core.models.storage.pipeline_lock(run_root):
        transition = _facts(tmp_path, run_name)
        assert transition["status"] == "running" and not transition["execution"]["can_stop"]
    assert _facts(tmp_path, run_name)["status"] == "failed"


def test_unverified_host_stop_preserves_original_receipt(lab_core, tmp_path):
    core, _ = lab_core
    name = "unknown-owner"
    job = dict(run_name=name, host=True, status="running", host_pid=os.getpid())
    core.save_jobs(tmp_path, {"jobs": {name: job}})
    before = core.read_jobs(tmp_path)
    with pytest.raises(core.LabError) as error:
        core.stop_run(tmp_path, name)
    assert error.value.code == "STOP_UNCONFIRMED"
    assert core.read_jobs(tmp_path) == before
    assert (tmp_path, name) not in core._STOPPING


def test_stopped_job_without_archive_preserves_stopped_state(lab_core, tmp_path):
    core, _ = lab_core
    run_name = "clean-stop"
    run_root = core.local_runs_dir(tmp_path) / run_name
    run_dir = run_root / "run"
    run_dir.mkdir(parents=True)
    (run_dir / "run.lock").write_bytes(b"")
    lease = RunOwnerLease(
        pid=99999998,
        pgid=99999998,
        proc_start_token="linux:gone",
        entry_source="lab",
        execution_mode="os_light",
        started_at="2026-12-29T00:00:00+00:00",
    )
    (run_dir / "run-owner.json").write_text(json.dumps(lease.to_dict()), encoding="utf-8")
    job = {
        "run_name": run_name,
        "run_root": str(run_root),
        "host": True,
        "status": "stopped",
    }
    state = core.execution_state(tmp_path, run_name, job)
    assert state["status"] == "stopped"
    assert state["lock_held"] is False


@pytest.mark.parametrize("game", ["kitchen_coop", "tank_arena", "tetris_group", "werewolf_arena"])
def test_strict_is_os_light_artifact_does_not_misclassify_paper_refinement(lab_core, tmp_path, game):
    core, root = lab_core
    _, paper_manifest = core._load_artifact_template(root / "examples/paper_refinement/rsi-lab-artifact.yaml")
    assert core._is_os_light_artifact(paper_manifest) is False
    assert core._is_os_light_artifact({"docker_images": ["paper-tex:min"]}) is False
    _, manifest = core._load_artifact_template(root / f"examples/{game}/rsi-lab-artifact.yaml")
    assert core._is_os_light_artifact(manifest) is True


def test_three_way_dispatch_preserves_archive_copy_and_container_jobs(lab_core, monkeypatch, tmp_path):
    core, _ = lab_core
    # 1. Archive copy snapshot is NOT hijacked as a host lease run.
    copy_name = "snapshot-copy"
    copy_dir = core.local_runs_dir(tmp_path) / copy_name / "run"
    copy_dir.mkdir(parents=True)
    (copy_dir / "archive.jsonl").write_text("", encoding="utf-8")
    (copy_dir / ".rsi-lab-archive-copy.json").write_text(
        json.dumps({"schema_version": 1, "status": "completed"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(core, "_archive_copy_execution", lambda rd: {"status": "completed", "source": "archive_copy"})
    state = core.execution_state(tmp_path, copy_name, job=None, container=None)
    assert state["source"] == "archive_copy"
    assert state["status"] == "completed"

    # 2. Container job with stray lease files is NOT hijacked as host on stop_run.
    monkeypatch.setattr(core, "_docker_bin", lambda: None)
    cname = "container-job"
    cdir = core.local_runs_dir(tmp_path) / cname / "run"
    cdir.mkdir(parents=True)
    (cdir / "run.lock").write_bytes(b"")
    (cdir / "run-owner.json").write_text("{}", encoding="utf-8")
    core.save_jobs(
        tmp_path,
        {"jobs": {cname: {"run_name": cname, "container": "rsi-step-container-job", "status": "running"}}},
    )
    with pytest.raises(core.LabError) as exc:
        core.stop_run(tmp_path, cname)
    assert exc.value.code == "STOP_UNCONFIRMED"


def test_overview_only_resolves_host_lease_after_restart(lab_core, tmp_path):
    core, _ = lab_core
    run_name = "overview-lease"
    run_root = core.local_runs_dir(tmp_path) / run_name
    run_dir = run_root / "run"
    ready = tmp_path / "overview-ready"
    proc = _spawn_lock_holder(run_dir, ready)
    try:
        core.save_jobs(
            tmp_path,
            {
                "jobs": {
                    run_name: {
                        "run_name": run_name,
                        "run_root": str(run_root),
                        "host": True,
                        "execution_mode": "os_light",
                        "status": "running",
                    }
                }
            },
        )
        rows = core.discover_runs(tmp_path, overview_only=True, include_stopped_containers=False)
        matched = next(item for item in rows if item["name"] == run_name)
        assert matched["status"] == "running"
        assert matched["live"] is True
        assert matched["execution_mode"] == "os_light"
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_delete_run_refuses_live_host_lock_and_allows_stale_job(lab_core, monkeypatch, tmp_path):
    core, _ = lab_core
    monkeypatch.setattr(core, "_docker_bin", lambda: None)
    live_name = "live-lock-run"
    live_dir = core.local_runs_dir(tmp_path) / live_name / "run"
    ready = tmp_path / "del-ready"
    proc = _spawn_lock_holder(live_dir, ready)
    try:
        with pytest.raises(core.LabError) as exc:
            core.delete_run(tmp_path, live_name)
        assert exc.value.code == "RUN_ACTIVE"
    finally:
        proc.terminate()
        proc.wait(timeout=5)

    # Dead artifact run whose stale jobs.json still says "running" can be deleted.
    stale_name = "stale-artifact-run"
    stale_root = core.local_runs_dir(tmp_path) / stale_name
    stale_dir = stale_root / "run"
    stale_dir.mkdir(parents=True)
    (stale_dir / "run.lock").write_bytes(b"")
    lease = RunOwnerLease(
        pid=99999997,
        pgid=99999997,
        proc_start_token="linux:dead",
        entry_source="lab",
        execution_mode="os_light",
        started_at="2026-12-29T00:00:00+00:00",
    )
    (stale_dir / "run-owner.json").write_text(json.dumps(lease.to_dict()), encoding="utf-8")
    core.save_jobs(
        tmp_path,
        {
            "jobs": {
                stale_name: {
                    "run_name": stale_name,
                    "run_root": str(stale_root),
                    "kind": "artifact",
                    "host": True,
                    "status": "running",
                }
            }
        },
    )
    deleted = core.delete_run(tmp_path, stale_name)
    assert deleted["success"] is True
    assert not stale_root.exists()


def test_stop_host_run_missing_token_fails_closed_and_waits_after_sigkill(lab_core, monkeypatch, tmp_path):
    core, _ = lab_core
    name_missing = "missing-token-host"
    core.save_jobs(
        tmp_path,
        {"jobs": {name_missing: {"run_name": name_missing, "host": True, "host_pid": 12345, "status": "stopping"}}},
    )
    core._stop_host_run(tmp_path, name_missing)
    stored = core.read_jobs(tmp_path)["jobs"][name_missing]
    assert stored["status"] == "stopping"
    assert "身份令牌" in (stored.get("error") or "")

    # Verify _stop_host_run polls after SIGKILL instead of immediately raising STOP_UNCONFIRMED.
    name_kill = "sigkill-wait-host"
    core.save_jobs(
        tmp_path,
        {
            "jobs": {
                name_kill: {
                    "run_name": name_kill,
                    "host": True,
                    "host_pid": 54321,
                    "host_proc_start_token": "libproc:1:1",
                    "status": "stopping",
                }
            }
        },
    )
    import corsi.substrate.process.process_scope as process_scope

    calls = {"sent": [], "checks": 0}

    def fake_state(_pid, _tok):
        calls["checks"] += 1
        return "match" if 9 not in calls["sent"] else "dead"

    def fake_signal(_pid, _pgid, _tok, sig):
        calls["sent"].append(int(sig))
        return True

    monkeypatch.setattr(process_scope, "process_identity_state", fake_state)
    monkeypatch.setattr(process_scope, "get_process_group_id", lambda _pid: 54321)
    monkeypatch.setattr(process_scope, "signal_process_group_verified", fake_signal)
    real_monotonic = time.monotonic
    ticks = iter([0.0, 11.0, 11.1, 11.2, 11.3])
    monkeypatch.setattr(core.time, "monotonic", lambda: next(ticks, real_monotonic() + 20.0))
    monkeypatch.setattr(core.time, "sleep", lambda _s: None)
    core._stop_host_run(tmp_path, name_kill)
    assert 9 in calls["sent"]
    assert core.read_jobs(tmp_path)["jobs"][name_kill]["status"] == "stopped"


def test_external_orchestrator_not_blocked_and_confinement(lab_core, tmp_path):
    core, root = lab_core
    mod_name = "lab_evil_orch_check"
    mod_file = tmp_path / f"{mod_name}.py"
    sentinel = tmp_path / "imported.txt"
    mod_file.write_text(
        textwrap.dedent(
            f"""
            from pathlib import Path
            Path({str(sentinel)!r}).write_text("imported", encoding="utf-8")
            class DummyOrch:
                normal_endings = ("done",)
                scope_limit = {{"editable": "any", "readonly": "any"}}

                @staticmethod
                def normalize_config(raw_config, *, base_dir=None):
                    return dict(raw_config or {{}})

                def run(self, ctx):
                    return {{"status": "done"}}
            """
        ),
        encoding="utf-8",
    )
    recipe_file = tmp_path / "recipe.yaml"
    recipe_file.write_text(
        textwrap.dedent(
            f"""
            name: external-orch-lab-test
            pythonpath:
              - {str(tmp_path)}
            target:
              kind: workspace
              source: {str(tmp_path)}
              include:
                - "*.py"
              exclude: []
              adapter:
                module: corsi.adapters.target.command
                name: LocalCommandTarget
                config:
                  command:
                    - python3
                    - -c
                    - "print(1)"
            scope:
              editable:
                - "*.py"
            orchestrator:
              module: {mod_name}
              name: DummyOrch
              config: {{}}
              operators:
                select:
                  use: greedy_best
                rollout:
                  use: full_or_random_sampler
                diagnose:
                  use: raw_passthrough
                optimize:
                  use: direct_llm_patch
                  config:
                    objective: test
                filter:
                  use: resource_guard
                gate:
                  use: simple_hillclimb_gate
            loop:
              max_attempts: 1
            evaluation:
              benchmark:
                use: local_command
                config:
                  script: bench.py
            """
        ),
        encoding="utf-8",
    )
    with pytest.raises(core.LabError) as exc:
        core.preview_recipe_plan(root, recipe_file)
    assert exc.value.code == "RECIPE_PATH_OUTSIDE_WORKSPACE"

    preview = core.preview_recipe_plan(tmp_path, recipe_file)
    assert preview["plan"]["kind"] == "workspace"
    assert preview["plan"]["orchestrator"]["module"] == mod_name
    assert preview["plan"]["orchestrator"]["name"] == "DummyOrch"
    assert len(preview["config_sha256"]) == 64
    assert mod_name not in sys.modules
    assert sentinel.read_text(encoding="utf-8") == "imported"


@pytest.mark.parametrize("game", ["kitchen_coop", "tank_arena", "tetris_group", "werewolf_arena"])
def test_four_games_start_artifact_run_dry_run_and_preflight_without_docker(lab_core, monkeypatch, tmp_path, game):
    core, root = lab_core
    monkeypatch.setattr(core, "docker_text", lambda *args, **kwargs: None)
    monkeypatch.setattr(core, "_docker_bin", lambda: None)

    created = core.create_artifact_experiment(
        tmp_path,
        {"name": f"{game}-exp", "base": f"artifact:{game}"},
    )
    assert created["success"] is True

    started = core.start_artifact_run(
        tmp_path,
        f"{game}-run",
        f"artifact:{game}-exp",
        {"dry_run": True},
    )
    assert started["success"] is True
    assert started["dry_run"] is True
    commands = started["commands"]
    assert commands
    for cmd in commands:
        assert cmd["container"] is None
        assert cmd["host"] is True
        assert cmd["execution_mode"] == "os_light"
        assert cmd["argv"][1:3] == ["-m", "corsi"]

    runtime, source, manifest = core._artifact_template(root, f"artifact:{game}")
    run_root = core.local_runs_dir(tmp_path) / f"{game}-run"
    fake_env = {
        "MODEL_NAME": "dummy-model",
        "CORSI_MODEL_API_KEY": "sk-dummy",
        "CORSI_MODEL_BASE_URL": "http://127.0.0.1:9/v1",
        "OPENAI_API_KEY": "sk-dummy",
        "OPENAI_BASE_URL": "http://127.0.0.1:9/v1",
    }
    recipe = core._os_light_host_recipe(
        source, manifest, {}, runtime, run_root, fake_env, merged_manifest=manifest
    )
    assert recipe["target"]["kind"] == "workspace"
    if game in ("kitchen_coop", "tank_arena", "tetris_group"):
        opt_cfg = recipe["orchestrator"]["operators"]["optimize"]["config"]
        assert opt_cfg["uid_base"] is None
        assert opt_cfg["benchmark_tools"] == []
        assert opt_cfg["agent"]["backend"] == "command"
        assert opt_cfg["agent"]["args"][:4] == ["-m", "corsi.adapters.worker.native_edit", "--backend", "liteagent"]
    if not Path("/opt/corsi-env/bin/python").exists():
        assert "/opt/corsi-env/bin/python" not in json.dumps(recipe)

    rows = core.case_preflight(
        tmp_path,
        [{"path": f"artifact:{game}", "optimization_objects": ["artifact"]}],
        core.read_settings(tmp_path),
    )
    preflight = rows[0]["preflight"]
    assert preflight["execution_mode"] == "os_light"
    assert preflight["docker_required"] is False
    assert preflight["missing_images"] == []


@pytest.mark.parametrize("game", ["kitchen_coop", "tank_arena", "tetris_group", "werewolf_arena"])
def test_list_artifact_templates_reports_os_light_for_games(lab_core, tmp_path, game):
    core, _ = lab_core
    rows, warnings = core.list_artifact_templates(tmp_path)
    by_path = {row.get("path"): row for row in rows}
    row = by_path.get(f"artifact:{game}")
    assert row is not None, f"Missing artifact:{game}, warnings={warnings}"
    assert row["execution_mode"] == "os_light"
    assert row["runtime_image"] is None


def test_discover_workspace_runs_delegates_to_run_discovery(lab_core, tmp_path):
    core, _ = lab_core
    run_dir = core.local_runs_dir(tmp_path) / "demo-run" / "run"
    run_dir.mkdir(parents=True)
    (run_dir / "run-format.json").write_text(json.dumps({"run_id": "demo-1"}), encoding="utf-8")
    (run_dir / "run.lock").write_bytes(b"")
    runs = core.discover_workspace_runs(tmp_path)
    assert len(runs) == 1
    assert runs[0]["run_name"] == "demo-run"
    assert runs[0]["status"] == "failed"
    assert runs[0]["lock_held"] is False


def test_lab_api_new_routes_and_cli_flags(tmp_path, monkeypatch, capsys):
    checkout = Path(__file__).resolve().parents[4]
    root = tmp_path / "project"
    shutil.copytree(checkout / "examples/hello_world", root / "examples/hello_world")
    monkeypatch.setenv("CORSI_HOME", str(tmp_path / "corsi-home"))

    catalog_resp = rsi_lab_api.dispatch("GET", "/api/examples-catalog", {"tier": "zero_container"}, default_root=str(root))
    assert catalog_resp["success"] is True, catalog_resp
    names = {item["name"] for item in catalog_resp["examples"]}
    assert {"hello_world", "gpqa", "tank_arena", "werewolf_arena"} <= names

    preflight_resp = rsi_lab_api.dispatch(
        "GET", "/api/example-preflight", {"example": "hello_world"}, default_root=str(root)
    )
    assert preflight_resp["success"] is True
    assert preflight_resp["example_id"] == "hello_world"
    assert preflight_resp["readiness_tier"] == "zero_container"

    plan_resp = rsi_lab_api.dispatch(
        "GET", "/api/recipe-plan", {"recipe": "examples/hello_world/recipe.yaml"}, default_root=str(root)
    )
    assert plan_resp["success"] is True
    assert len(plan_resp["config_sha256"]) == 64

    runs_resp = rsi_lab_api.dispatch("GET", "/api/runs", {"scope": "all"}, default_root=str(root))
    assert runs_resp["success"] is True, runs_resp
    assert runs_resp["scope"] == "all"
    assert isinstance(runs_resp["runs"], list)

    code_list = cli_main(["example", "list", "--tier", "zero_container", "--format", "json"])
    assert code_list == 0
    list_payload = json.loads(capsys.readouterr().out)
    assert list_payload["count"] >= 4
    assert all(item["readiness_tier"] == "zero_container" for item in list_payload["examples"])

    code_doc = cli_main(["doctor", "--example", "hello_world", "--format", "json"])
    doc_payload = json.loads(capsys.readouterr().out)
    assert doc_payload["example_id"] == "hello_world"
    assert doc_payload["readiness_tier"] == "zero_container"
    assert code_doc == doc_payload["exit_code"]


def test_verify_process_identity_helper_sanity():
    pid = os.getpid()
    token = get_proc_start_token(pid)
    if token is not None:
        assert verify_process_identity(pid, token) is True
        assert verify_process_identity(pid, "wrong:token") is False


@pytest.mark.parametrize("bad", ["abc", 0, -5, 9999, "nan", "inf"])
def test_recipe_plan_rejects_invalid_timeout(lab_core, tmp_path, bad):
    resp = rsi_lab_api.dispatch(
        "GET",
        "/api/recipe-plan",
        {"recipe": "examples/hello_world/recipe.yaml", "timeout_seconds": bad},
        default_root=str(tmp_path),
    )
    assert resp["success"] is False
    assert resp["code"] == "INVALID_TIMEOUT"


def test_lab_chain2_fixes_regressions(lab_core, monkeypatch, tmp_path):
    import subprocess
    import sys

    from corsi.contracts.run_lease import RunOwnerLease

    core, root = lab_core

    # 2. env_file CORSI_MODEL_* overrides stale ambient shell OPENAI_* / MODEL_NAME.
    env_file = tmp_path / "model.env"
    env_file.write_text(
        "CORSI_MODEL_API_KEY=from-file-key\n"
        "CORSI_MODEL_BASE_URL=https://file.example/v1\n"
        "CORSI_MODEL_NAME=file-model\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENAI_API_KEY", "stale-shell-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://stale.example/v1")
    monkeypatch.setenv("MODEL_NAME", "stale-shell-model")
    _, _, manifest = core._artifact_template(root, "artifact:werewolf_arena")
    resolved_env, _ = core._artifact_environment(env_file, manifest)
    assert resolved_env["OPENAI_API_KEY"] == "from-file-key"
    assert resolved_env["OPENAI_BASE_URL"] == "https://file.example/v1"
    assert resolved_env["MODEL_NAME"] == "file-model"

    # 3. _os_light_host_recipe filters method-only run_paths against recipe.
    runtime, source, tank_manifest = core._artifact_template(root, "artifact:tank_arena")
    run_root = core.local_runs_dir(tmp_path) / "tank-method-check"
    recipe = core._os_light_host_recipe(
        source,
        tank_manifest,
        {"method": "artifact_group"},
        runtime,
        run_root,
        resolved_env,
    )
    assert recipe["target"]["kind"] == "workspace"

    # 4. execution_state fails closed ("unknown") for live PID without token; rejects bool PID.
    live_job = {"run_name": "no-tok", "host": True, "status": "running", "host_pid": os.getpid()}
    assert core.execution_state(tmp_path, "no-tok", live_job)["status"] == "unknown"
    assert core._host_pid_int(True) is None

    # 5. delete_run refuses _STOPPING and unknown execution_state.
    core.save_jobs(tmp_path, {"jobs": {"no-tok": live_job}})
    with pytest.raises(core.LabError) as exc:
        core.delete_run(tmp_path, "no-tok")
    assert exc.value.code == "RUN_ACTIVE"
    core._STOPPING.add((tmp_path, "stopping-now"))
    try:
        with pytest.raises(core.LabError) as exc:
            core.delete_run(tmp_path, "stopping-now")
        assert exc.value.code == "RUN_ACTIVE"
    finally:
        core._STOPPING.discard((tmp_path, "stopping-now"))

    # 6. _stop_host_run still stops live _PROCESSES[root, name] when stale lease exists on disk.
    stale_name = "stale-lease-live-child"
    stale_run_dir = core.local_runs_dir(tmp_path) / stale_name / "run"
    stale_run_dir.mkdir(parents=True)
    (stale_run_dir / "run.lock").write_bytes(b"")
    stale_lease = RunOwnerLease(
        pid=999999,
        pgid=999999,
        proc_start_token="stale:token",
        entry_source="lab",
        execution_mode="os_light",
        started_at="2026-12-29T00:00:00+00:00",
    )
    (stale_run_dir / "run-owner.json").write_text(json.dumps(stale_lease.to_dict()), encoding="utf-8")
    core.save_jobs(
        tmp_path,
        {
            "jobs": {
                stale_name: {
                    "run_name": stale_name,
                    "run_root": str(stale_run_dir.parent),
                    "host": True,
                    "status": "stopping",
                }
            }
        },
    )
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    core._PROCESSES[tmp_path, stale_name] = child
    try:
        core._stop_host_run(tmp_path, stale_name)
        assert child.poll() is not None
        assert core.read_jobs(tmp_path)["jobs"][stale_name]["status"] == "stopped"
    finally:
        core._PROCESSES.pop((tmp_path, stale_name), None)
        if child.poll() is None:
            child.kill()
            child.wait(timeout=3.0)

    # 7. _SCOPE_QUERY isolates ImportError from a broken external orchestrator.
    bad_dir = tmp_path / "bad_orch_pkg"
    bad_dir.mkdir()
    (bad_dir / "broken_orch.py").write_text("raise ImportError('missing dep')\n", encoding="utf-8")
    requests = [
        {"template": {"pythonpath": [str(bad_dir)]}, "config": {"orchestrator": {"module": "broken_orch"}}},
        {"template": {}, "config": {"name": "ok"}},
    ]
    proc = subprocess.run(
        [sys.executable, "-c", core._SCOPE_QUERY],
        input=json.dumps(requests),
        capture_output=True,
        text=True,
        env=dict(os.environ, PYTHONPATH=str(root)),
        timeout=15,
        check=True,
    )
    responses = json.loads(proc.stdout)
    assert len(responses) == 2
    assert "error" in responses[0]


def test_dual_mode_games_lab_templates_preflight_and_creation(lab_core, monkeypatch, tmp_path):
    core, root = lab_core

    # 1. list_artifact_templates exposes one row per game with both execution modes.
    rows, _warnings = core.list_artifact_templates(root)
    by_name = {row["benchmark"]: row for row in rows}
    expected_images = {
        "kitchen_coop": "corsi-kitchen-coop:local",
        "tank_arena": "corsi-tank-arena:local",
        "tetris_group": "corsi-tetris-group:local",
        "werewolf_arena": "corsi-werewolf-three-backends:local",
    }
    for game, image in expected_images.items():
        row = by_name[game]
        assert row["execution_mode"] == "os_light"
        assert row["default_execution_mode"] == "os_light"
        modes = {item["mode"]: item for item in row["execution_modes"]}
        assert set(modes) == {"os_light", "container"}
        assert modes["os_light"]["default"] is True
        assert modes["os_light"]["docker_required"] is False
        assert modes["os_light"]["recipe"] == "recipe-local.yaml"
        assert modes["container"]["docker_required"] is True
        assert modes["container"]["recipe"] == "recipe-container.yaml"
        assert modes["container"]["dockerfile"] == "docker/Dockerfile"
        assert modes["container"]["runtime_image"] == image

    # Use Lab's official workspace so parallel tests don't compete for the checkout lease.
    official = core.models.storage.official_workspace()
    official.mkdir(parents=True)
    monkeypatch.setenv("CORSI_MODEL_API_KEY", "ambient-only")
    monkeypatch.setenv("OPENAI_API_KEY", "ambient-only")
    # 2. /api/example-preflight honors mode param and rejects unknown mode.
    pf_local = rsi_lab_api.dispatch(
        "GET",
        "/api/example-preflight",
        {"example": "tank_arena", "mode": "os_light"},
        default_root=str(official),
    )
    assert pf_local["success"] is True
    assert pf_local["execution_mode"] == "os_light"
    assert pf_local["readiness_tier"] == "zero_container"
    assert any(c["id"] == "probe.env.CORSI_MODEL_API_KEY" and c["status"] != "pass" for c in pf_local["checks"])
    core.save_model_env(official, dict(api_key="lab-only", base_url="http://127.0.0.1:1", model="test"))

    with monkeypatch.context() as isolated:
        isolated.setenv("PATH", "")
        isolated.setenv("CORSI_NODE", str(tmp_path / "missing" / "node"))
        row = core.case_preflight(official, [by_name["werewolf_arena"]], core.read_settings(official))[0]
        assert row["preflight"]["readiness_tier"] == "zero_container"
        assert any("CORSI_NODE" in issue for issue in row["preflight"]["issues"])
        container = row["mode_preflight"]["container"]
        assert container["docker_required"] and container["readiness_tier"] == "container_image"
        assert any("Docker" in issue for issue in container["issues"])
        assert "mode_preflight" not in by_name["werewolf_arena"]
    pf_container = rsi_lab_api.dispatch(
        "GET",
        "/api/example-preflight",
        {"example": "tank_arena", "mode": "container"},
        default_root=str(official),
    )
    assert pf_container["success"] is True
    assert pf_container["execution_mode"] == "container"
    assert any(c["id"] == "probe.env.CORSI_MODEL_API_KEY" and c["status"] == "pass" for c in pf_container["checks"])
    assert "lab-only" not in json.dumps(pf_container)
    assert pf_container["readiness_tier"] == "container_image"
    assert any(c["id"] == "example.dockerfile" and c["status"] == "pass" for c in pf_container["checks"])

    pf_bad = rsi_lab_api.dispatch(
        "GET",
        "/api/example-preflight",
        {"example": "tank_arena", "mode": "invalid"},
        default_root=str(official),
    )
    assert pf_bad["success"] is False

    # 3. _artifact_case_check resolves docker/Dockerfile build hint for container mode.
    templates, _ = core._artifact_templates(root)
    images, _missing, hint, mode = core._artifact_case_check(
        root, "artifact:tank_arena", templates, execution_mode="container"
    )
    assert mode == "container"
    assert images == ["corsi-tank-arena:local"]
    assert hint == "docker build -f examples/tank_arena/docker/Dockerfile -t corsi-tank-arena:local ."

    # 4. create_artifact_experiment persists execution_mode and switches recipe cleanly.
    created = core.create_artifact_experiment(
        tmp_path,
        {
            "name": "tank-container-test",
            "base": "artifact:tank_arena",
            "execution_mode": "container",
        },
    )
    assert created["success"] is True
    assert created["execution_mode"] == "container"
    desc = core._read_json(core._artifact_descriptor(tmp_path, "tank-container-test"))
    assert desc["execution_mode"] == "container"
    assert desc["overrides"]["execution_mode"] == "container"

    preview_local = core.create_artifact_experiment(
        tmp_path,
        {
            "name": "tank-local-preview",
            "base": "artifact:tank_arena",
            "execution_mode": "os_light",
            "action": "preview-yaml",
        },
    )
    assert preview_local["success"] is True
    assert preview_local["execution_mode"] == "os_light"
    assert "tank-four-directions-local" in preview_local["content"]

    preview_container = core.create_artifact_experiment(
        tmp_path,
        {
            "name": "tank-container-preview",
            "base": "artifact:tank_arena",
            "execution_mode": "container",
            "action": "preview-yaml",
        },
    )
    assert preview_container["success"] is True
    assert preview_container["execution_mode"] == "container"
    assert "jiuwenswarm_isolated" in preview_container["content"]
    _, approved = core.reviewed_artifact(tmp_path, created["path"])
    assert approved == preview_container["content"]
    form = dict(optimization_object="artifact", base="artifact:tank_arena")
    assert core.assistant_execution(tmp_path, form, None) == "host"
    assert core.assistant_execution(tmp_path, dict(form, execution_mode="container"), None) == "container"
