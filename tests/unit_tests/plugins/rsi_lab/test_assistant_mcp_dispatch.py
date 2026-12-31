# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Focused tests for auth ack, dispatch recovery/lock, MCP follow-up chat, and records paths."""

from __future__ import annotations

import json
import shutil
import threading
import time
from pathlib import Path

import pytest
import yaml

from corsi.application.assistant_recipes import compile_review, propose_recipe, recipe_request
from corsi.application.assistant_service import (
    AssistantSessionService,
    _resume_plan,
    operator_agent_backends,
    requires_ack,
)
from corsi.application.assistant_store import AssistantStore, legacy_host_archive, official_workspace
from corsi.lab.tools import rsi_lab_core as core
from corsi.lab.tools import rsi_lab_experiment_assistant as assistant
from corsi.mcp.tools import CorsiMcpService
from tests.support.paths import PROJECT

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("CORSI_HOME", str(tmp_path / "home"))


def _write_archive_run(run_dir: Path, record_id: str = "rec-1") -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "manifest.json").write_text(json.dumps({"run_id": "run-demo-1"}), encoding="utf-8")
    record = {
        "event": {
            "run_id": "run-demo-1",
            "record_id": record_id,
            "type": "evaluation_done",
            "metadata": {"score": 0.75},
        }
    }
    (run_dir / "archive.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")


class _FakeRegistry:
    def __init__(self, ready_planners: list[str], rev: str = "rev-1"):
        self._ready = ready_planners
        self._rev = rev

    def revision(self):
        return self._rev

    def require(self, role, backend):
        if role == "planner" and backend not in self._ready:
            raise ValueError(f"planner {backend} unavailable")

    def view(self):
        return {
            "revision": self._rev,
            "items": [
                {"id": name, "connected": True, "ready": ["planner"], "roles": ["planner"]}
                for name in self._ready
            ],
        }


def test_operator_agent_backends_covers_all_operator_shapes():
    config = {
        "orchestrator": {
            "operators": {
                "optimize": {"config": {"agent": {"backend": "liteagent"}}},
                "mutate": {"config": {"agent": {"backend": "codex"}}},
            },
            "config": {
                "stages": [
                    {
                        "operators": {
                            "refine": {
                                "config": {
                                    "role_agents": {
                                        "reviewer": {"backend": "claude"},
                                        "dup": {"backend": "codex"},
                                    }
                                }
                            }
                        }
                    }
                ]
            },
        },
        "operators": {
            "evaluate": {"config": {"agent": {"backend": "dsh"}}},
        },
    }
    assert operator_agent_backends(config) == ["liteagent", "codex", "claude", "dsh"]


def test_requires_host_auth_ack_for_mutate_operator_in_compile_review_and_resume(tmp_path, monkeypatch):
    import corsi.application.plan as plan_mod
    import corsi.application.recipe.composition as comp_mod

    config = {
        "name": "mutate-demo",
        "target": {"kind": "agent", "backend": "liteagent"},
        "orchestrator": {
            "use": "default",
            "operators": {
                "mutate": {"config": {"agent": {"backend": "codex"}}},
            },
        },
        "loop": {"max_attempts": 1, "budget": {}},
    }
    content = yaml.safe_dump(config, sort_keys=False, allow_unicode=True)
    fake_plan = {
        "name": "mutate-demo",
        "kind": "workspace",
        "config": config,
        "algorithm": {"strategy": "default", "preset": None, "maturity": "GA"},
        "orchestrator": {"use": "default", "operators": {"mutate": {"config": {"agent": {"backend": "codex"}}}}},
        "target": {"kind": "agent", "backend": "liteagent", "resources": None},
        "scope": {"editable": [], "readonly": [], "scope_limit": "none"},
        "evaluation": {"benchmark": "dummy", "variant": None, "profile": None, "counts": None},
        "environment": {"execution": "process", "images": [], "broker_required": False},
        "model_and_budget": {"target_model": {}, "worker_model": {}, "loop": {"max_attempts": 1}, "budget": {}},
        "provenance": {},
    }
    monkeypatch.setattr(comp_mod, "read_document", lambda *a, **kw: None)
    monkeypatch.setattr(plan_mod, "build_plan", lambda *a, **kw: fake_plan)
    monkeypatch.setattr(plan_mod, "format_plan_text", lambda p: "plan")
    compiled = compile_review(str(tmp_path / "recipe.yaml"), content, str(tmp_path / "dest.yaml"))
    assert compiled["external_operator"] == "codex"
    assert compiled["summary"]["worker"] == "codex"
    assert requires_ack(
        {
            "summary": compiled["summary"],
            "roles": {"worker": {"backend": compiled["external_operator"], "external": True}},
        }
    )

    plan, ack = _resume_plan(content, {"host": True}, {"summary": {"execution": "host", "target": "liteagent"}})
    assert ack is True
    assert plan["worker"] == "codex"


def test_mcp_followup_chat_empty_and_explicit_planner_and_legacy_answer(tmp_path, monkeypatch):
    source = tmp_path / "recipe.yaml"
    shutil.copyfile(PROJECT / "examples/hello_world/recipe.yaml", source)
    svc = CorsiMcpService(workspace_root=tmp_path)
    proposed = svc.run_start("recipe.yaml", "demo-run")
    thread_id = proposed["run_id"]
    directory = tmp_path / "local_runs/.rsi_lab/experiment-assistant" / thread_id
    state = json.loads((directory / "status.json").read_text(encoding="utf-8"))
    assert state["kind"] == "experiment-assistant"
    assert state["control_only"] is True

    # Simulate approved & started MCP thread.
    core.save_jobs(
        tmp_path,
        {
            "jobs": {
                "demo-run": {
                    "run_name": "demo-run",
                    "experiment": state["experiment"],
                    "status": "completed",
                    "started_at": "first",
                }
            }
        },
    )
    uid = core.read_jobs(tmp_path)["jobs"]["demo-run"]["experiment_uid"]
    state.update(status="started", run_name="demo-run", experiment_uid=uid)
    core.write_managed_json(directory / "status.json", state)
    monkeypatch.setattr(
        core,
        "describe_run",
        lambda root, name, read_only=True: {"name": name, "status": "completed", "phase": "done", "resume_available": False},
    )

    def _run_followup(planner_runtime: str, *, with_registry: bool, legacy: bool = False):
        cur = json.loads((directory / "status.json").read_text(encoding="utf-8"))
        if legacy:
            cur.pop("control_only", None)
            cur.pop("planner_runtime", None)
            cur.pop("planner_model", None)
            cur.pop("planner_version", None)
            cur.pop("planner_default", None)
            cur.pop("planner_profile", None)
            core.write_managed_json(directory / "status.json", cur)
            pub = assistant._public(core, directory, cur)
            assert pub["control_only"] is True

        done = threading.Event()
        captured_options = {}

        def fake_launch(dest, port, **options):
            captured_options.update(options)
            rev = options.get("revision", cur["revision"] + 1)
            receipt = {
                "provider": "standalone",
                "revision": rev,
                "result_kind": "answer",
                "stream": {"seq": 1, "text": "ok", "reasoning": "", "reply": "回复完成", "steps": []},
            }
            core.write_managed_json(dest / "agent-session.json", receipt)
            done.set()
            return 0

        monkeypatch.setattr(core.models, "planner_binding", lambda *a: {
            "planner_profile": "p1", "planner_version": "v1", "planner_default": "m1"
        })
        token = core.models.registry.set(_FakeRegistry(["liteagent"]) if with_registry else None)
        try:
            started = assistant.plan_experiment(
                core,
                fake_launch,
                tmp_path,
                "解释一下结果",
                19000,
                job_id=thread_id,
                revision=cur["revision"],
                planner_runtime=planner_runtime,
            )
            assert done.wait(5)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                latest = assistant.status(core, tmp_path, thread_id)
                if latest["status"] != "planning":
                    return latest, json.loads((directory / "status.json").read_text(encoding="utf-8"))
                time.sleep(0.02)
            pytest.fail("follow-up chat did not finish")
        finally:
            core.models.registry.reset(token)
        return started, {}

    # 1. Empty planner_runtime WITHOUT registry: must NOT write planner_runtime="" and must accept standalone answer.
    res_no_reg, saved_no_reg = _run_followup("", with_registry=False, legacy=True)
    assert res_no_reg["status"] == "started"
    assert res_no_reg["reply"] == "回复完成"
    assert "planner_runtime" not in saved_no_reg

    # 2. Empty planner_runtime WITH registry: auto-selects liteagent.
    res_auto, saved_auto = _run_followup("", with_registry=True, legacy=True)
    assert res_auto["status"] == "started"
    assert saved_auto["planner_runtime"] == "liteagent"
    assert res_auto["reply"] == "回复完成"

    # 3. Explicit planner_runtime="liteagent" on unbound MCP thread: binds cleanly without error.
    res_explicit, saved_explicit = _run_followup("liteagent", with_registry=True, legacy=True)
    assert res_explicit["status"] == "started"
    assert saved_explicit["planner_runtime"] == "liteagent"
    assert res_explicit["reply"] == "回复完成"


def test_decide_proposal_slow_dispatch_does_not_block_live_stream(tmp_path, monkeypatch):
    directory = tmp_path / "local_runs/.rsi_lab/experiment-assistant" / ("b" * 32)
    directory.mkdir(parents=True)
    preview = "name: slow-demo\n"
    job_name = "slow-demo"
    core.save_jobs(
        tmp_path,
        {
            "jobs": {
                job_name: {
                    "run_name": job_name,
                    "experiment": "recipe.yaml",
                    "status": "running",
                    "started_at": "first",
                }
            }
        },
    )
    uid = core.read_jobs(tmp_path)["jobs"][job_name]["experiment_uid"]
    run_dir = core.run_directory(tmp_path, job_name)
    (run_dir / "input").mkdir(parents=True)
    (run_dir / "input/recipe.yaml").write_text(preview, encoding="utf-8")
    state = {
        "id": directory.name,
        "owner": "standalone",
        "revision": 1,
        "status": "started",
        "run_name": job_name,
        "experiment": "recipe.yaml",
        "experiment_uid": uid,
        "history": [{"role": "user", "text": "stop"}],
        "summary": {"execution": "container"},
        "preview": preview,
    }
    core.write_managed_json(directory / "status.json", state)
    store = AssistantStore(tmp_path)
    store.save_turn(state)
    monkeypatch.setattr(
        core,
        "describe_run",
        lambda root, name, read_only=True: {"name": name, "status": "running", "execution": {"can_stop": True}},
    )
    card = assistant._service(core, directory).propose(state, "run_stop")

    entered = threading.Event()
    release = threading.Event()

    def slow_stop(root, name):
        entered.set()
        assert release.wait(5)
        return {"success": True}

    monkeypatch.setattr(core, "stop_run", slow_stop)
    errors: list[BaseException] = []

    def run_decide():
        try:
            assistant.decide_proposal(
                core, tmp_path, card["proposal_id"], {"id": directory.name}, approve=True
            )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    thread = threading.Thread(target=run_decide)
    thread.start()
    try:
        assert entered.wait(5)
        stream_done = threading.Event()

        def stream_update():
            assistant._update_live_stream(
                tmp_path / "local_runs/.rsi_lab/experiment-assistant" / ("c" * 32),
                1,
                {"stream": {"seq": 1, "text": "hi", "reasoning": "", "reply": "hi"}, "steps": []},
                None,
            )
            stream_done.set()

        updater = threading.Thread(target=stream_update)
        updater.start()
        assert stream_done.wait(1.0), "_update_live_stream was blocked by decide_proposal holding _LOCK"
        updater.join(timeout=2)
    finally:
        release.set()
        thread.join(timeout=5)
    assert not errors


def test_crashed_executing_proposal_recovers_on_delete_propose_control_and_mcp_request(tmp_path, monkeypatch):
    def _make_stuck_thread(name: str, *, origin: str = "ui"):
        source = tmp_path / f"{name}.yaml"
        if origin == "mcp":
            shutil.copyfile(PROJECT / "examples/hello_world/recipe.yaml", source)
            from corsi.application.recipe.editable import read_editable_recipe

            proposed = propose_recipe(tmp_path, read_editable_recipe(source), name, False)
            thread_id = proposed["run_id"]
            directory = tmp_path / "local_runs/.rsi_lab/experiment-assistant" / thread_id
            state = json.loads((directory / "status.json").read_text(encoding="utf-8"))
            service = AssistantSessionService(AssistantStore(tmp_path), directory)
            service.store.decide(
                proposed["proposal_id"],
                thread_id,
                approve=True,
                ack=True,
                read_binding=lambda c: service.binding_for(state, c),
            )
            return thread_id, directory, proposed["proposal_id"]

        directory = tmp_path / "local_runs/.rsi_lab/experiment-assistant" / name
        directory.mkdir(parents=True)
        run_name = f"run-{name[:8]}"
        core.save_jobs(
            tmp_path,
            {
                "jobs": {
                    run_name: {
                        "run_name": run_name,
                        "experiment": "recipe.yaml",
                        "status": "running",
                        "started_at": "first",
                    }
                }
            },
        )
        uid = core.read_jobs(tmp_path)["jobs"][run_name]["experiment_uid"]
        run_dir = core.run_directory(tmp_path, run_name)
        (run_dir / "input").mkdir(parents=True)
        (run_dir / "input/recipe.yaml").write_text("name: r\n", encoding="utf-8")
        state = {
            "id": name,
            "owner": "standalone",
            "revision": 1,
            "status": "started",
            "run_name": run_name,
            "experiment": "recipe.yaml",
            "experiment_uid": uid,
            "history": [{"role": "user", "text": "go"}],
            "summary": {"execution": "container"},
        }
        core.write_managed_json(directory / "status.json", state)
        store = AssistantStore(tmp_path)
        store.save_turn(state)
        monkeypatch.setattr(
            core,
            "describe_run",
            lambda root, rn, read_only=True: {"name": rn, "status": "running", "execution": {"can_stop": True}},
        )
        service = assistant._service(core, directory)
        card = service.propose(state, "run_stop")
        service.store.decide(
            card["proposal_id"],
            name,
            approve=True,
            ack=True,
            read_binding=lambda c: service.binding_for(state, c),
        )
        return name, directory, card["proposal_id"]

    # 1. Recover on delete_thread
    tid_del, dir_del, _ = _make_stuck_thread("d" * 32)
    assert AssistantStore(tmp_path).latest_proposal(tid_del)["status"] == "executing"
    assert assistant.delete_thread(core, tmp_path, tid_del)["success"] is True
    assert not dir_del.exists()

    # 2. Recover on propose_control (existing thread)
    tid_ctrl, _, _ = _make_stuck_thread("e" * 32)
    assert AssistantStore(tmp_path).latest_proposal(tid_ctrl)["status"] == "executing"
    proposed_ctrl = assistant.propose_control(core, tmp_path, {"id": tid_ctrl, "revision": 1, "action": "stop"})
    assert proposed_ctrl["action_proposal"]["status"] == "pending"

    # 3. Recover on MCP recipe_request
    tid_mcp, _, _ = _make_stuck_thread("mcp-stuck", origin="mcp")
    assert AssistantStore(tmp_path).latest_proposal(tid_mcp)["status"] == "executing"
    receipt = recipe_request(tmp_path, tid_mcp)
    assert receipt["proposal_status"] == "failed"


def test_report_read_records_paths_and_receipt_legacy_archive(tmp_path, monkeypatch):
    # Local project workspace
    project = tmp_path / "project"
    project.mkdir()
    local_run = project / "local_runs" / "local-demo"
    _write_archive_run(local_run, "rec-local")
    legacy_dir = legacy_host_archive(project)
    legacy_run = legacy_dir / "legacy-demo"
    _write_archive_run(legacy_run, "rec-legacy")

    other_project = tmp_path / "other-project"
    other_project.mkdir()
    other_legacy = legacy_host_archive(other_project) / "other-demo"
    _write_archive_run(other_legacy, "rec-other")

    config_dir = tmp_path / "home" / "config"
    _write_archive_run(config_dir / "secret-run", "rec-secret")

    svc = CorsiMcpService(workspace_root=project)
    assert svc.report_read_records(str(local_run))["events"][0]["record_id"] == "rec-local"
    assert svc.report_read_records("local_runs/local-demo")["events"][0]["record_id"] == "rec-local"
    assert svc.report_read_records(str(legacy_run))["events"][0]["record_id"] == "rec-legacy"
    assert svc.report_read_records("local_runs/legacy-demo")["events"][0]["record_id"] == "rec-legacy"
    assert svc._receipt_path(str(legacy_run)) == legacy_run

    # Symlink escape below local_runs and legacy archive must fail.
    local_link = project / "local_runs" / "escape-link"
    local_link.symlink_to(other_legacy)
    with pytest.raises(ValueError):
        svc.report_read_records(str(local_link))
    with pytest.raises(ValueError):
        svc.report_read_records("local_runs/escape-link")

    legacy_link = legacy_dir / "legacy-link"
    legacy_link.symlink_to(other_legacy)
    with pytest.raises(ValueError):
        svc.report_read_records(str(legacy_link))

    # Reject ~/.corsi/config and other project's .hosts/<other_id>.
    with pytest.raises(ValueError):
        svc.report_read_records(str(config_dir / "secret-run"))
    with pytest.raises(ValueError):
        svc.report_read_records(str(other_legacy))
    with pytest.raises(ValueError):
        svc._receipt_path(str(other_legacy))

    # Official workspace: allows ~/.corsi/runs/<name> & remaps local_runs/<name>, rejects .hosts/<other_id>.
    official = official_workspace()
    official.mkdir(parents=True)
    official_run = tmp_path / "home" / "runs" / "official-demo"
    _write_archive_run(official_run, "rec-official")
    official_svc = CorsiMcpService(workspace_root=official)
    assert official_svc.report_read_records(str(official_run))["events"][0]["record_id"] == "rec-official"
    assert official_svc.report_read_records("local_runs/official-demo")["events"][0]["record_id"] == "rec-official"
    with pytest.raises(ValueError):
        official_svc.report_read_records(str(other_legacy))
    official_link = tmp_path / "home" / "runs" / "official-link"
    official_link.symlink_to(other_legacy)
    with pytest.raises(ValueError):
        official_svc.report_read_records(str(official_link))


def test_decide_proposal_and_propose_control_do_not_deadlock(tmp_path, monkeypatch):
    """Concurrent approve and new-thread propose_control must share lock order _CONTROL_LOCK -> _LOCK."""
    import contextlib

    thread_id = "d" * 32
    directory = assistant._directory(core, tmp_path, thread_id)
    directory.mkdir(parents=True, exist_ok=True)
    run_name = "demo-run"
    core.save_jobs(
        tmp_path,
        {
            "jobs": {
                run_name: {
                    "run_name": run_name,
                    "experiment": "recipe.yaml",
                    "status": "running",
                    "started_at": "t1",
                }
            }
        },
    )
    uid = core.read_jobs(tmp_path)["jobs"][run_name]["experiment_uid"]
    run_dir = core.run_directory(tmp_path, run_name)
    (run_dir / "input").mkdir(parents=True, exist_ok=True)
    (run_dir / "input/recipe.yaml").write_text("name: r\n", encoding="utf-8")
    state = {
        "id": thread_id,
        "owner": "standalone",
        "status": "started",
        "revision": 1,
        "prompt": "lock order check",
        "history": [{"role": "user", "text": "lock order check"}],
        "run_name": run_name,
        "experiment": "recipe.yaml",
        "experiment_uid": uid,
        "summary": {"execution": "container"},
    }
    core.write_managed_json(directory / "status.json", state)
    store = AssistantStore(tmp_path)
    store.save_turn(state)
    monkeypatch.setattr(
        core,
        "describe_run",
        lambda root, name, read_only=True: {
            "name": name,
            "status": "running",
            "phase": "run",
            "execution": {"can_stop": True},
            "resume_available": False,
        },
    )
    service = assistant._service(core, directory)
    proposal = service.propose(state, "run_stop")
    in_control = threading.Event()
    release = threading.Event()
    control_lock = threading.RLock()

    @contextlib.contextmanager
    def _fake_control_dispatch():
        with control_lock:
            yield

    monkeypatch.setattr(core, "control_dispatch", _fake_control_dispatch)
    monkeypatch.setattr(
        core,
        "stop_run",
        lambda root, name: (in_control.set(), release.wait(2), {"success": True})[2],
    )
    monkeypatch.setattr(core, "require_experiment", lambda root, name, uid=None: {"name": name})

    errors = []

    def _approve():
        try:
            assistant.decide_proposal(
                core, tmp_path, proposal["proposal_id"], {"id": thread_id}, approve=True
            )
        except Exception as exc:  # pragma: no cover - surfaced by assertion below
            errors.append(exc)

    def _propose_new():
        try:
            assert in_control.wait(2)
            # Trigger while decide_proposal holds _CONTROL_LOCK and is about to acquire _LOCK.
            threading.Thread(target=lambda: (time.sleep(0.05), release.set()), daemon=True).start()
            assistant.propose_control(core, tmp_path, {"run_name": run_name, "action": "stop"})
        except Exception as exc:  # pragma: no cover - surfaced by assertion below
            errors.append(exc)

    t1 = threading.Thread(target=_approve)
    t2 = threading.Thread(target=_propose_new)
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert not t1.is_alive() and not t2.is_alive(), "deadlock between decide_proposal and propose_control"
    assert not errors, errors
