# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline unit tests for the top-level corsi/mcp/ entry shell."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from corsi.contracts.acp import ToolSideEffect
from corsi.mcp import CorsiMcpService, build_mcp_server


def _write_archive_run(run_dir: Path) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "manifest.json").write_text(json.dumps({"run_id": "run-demo-1"}), encoding="utf-8")
    record = {
        "event": {
            "run_id": "run-demo-1",
            "record_id": "rec-1",
            "type": "evaluation_done",
            "metadata": {"score": 0.75},
        }
    }
    (run_dir / "archive.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")


@pytest.mark.unit
def test_mcp_tool_specs_and_fastmcp_registration():
    specs = CorsiMcpService.tool_specs()
    by_name = {spec.name: spec.side_effect for spec in specs}
    assert by_name["catalog_list_examples"] is ToolSideEffect.READ_ONLY
    assert by_name["recipe_read"] is ToolSideEffect.READ_ONLY
    assert by_name["recipe_plan"] is ToolSideEffect.READ_ONLY
    assert by_name["doctor_check"] is ToolSideEffect.READ_ONLY
    assert by_name["report_read_records"] is ToolSideEffect.READ_ONLY
    assert by_name["recipe_patch"] is ToolSideEffect.WRITE_CONFIG
    assert by_name["run_prepare"] is ToolSideEffect.EXECUTE_RUN

    server = build_mcp_server()
    assert server.name == "corsi-mcp"


@pytest.mark.unit
def test_mcp_read_patch_conflict_and_report_records(tmp_path):
    svc = CorsiMcpService(workspace_root=tmp_path)
    recipe_path = tmp_path / "recipe.yaml"
    recipe_path.write_text(
        "name: mcp-demo\ntarget:\n  kind: workspace\n  source: ./seed\nloop:\n  max_attempts: 1\n",
        encoding="utf-8",
    )

    catalog = svc.catalog_list_examples()
    assert catalog["count"] >= 1
    first_name = catalog["examples"][0]["name"]
    assert svc.catalog_get_example(first_name)["name"] == first_name

    read_res = svc.recipe_read("recipe.yaml")
    assert "max_attempts: 1" in read_res["content"]

    patched = svc.recipe_patch(
        "recipe.yaml",
        expected_sha256=read_res["sha256"],
        patch={"loop": {"max_attempts": 2}},
        validate=False,
    )
    assert patched["status"] == "updated"
    assert patched["sha256"] != read_res["sha256"]

    conflict = svc.recipe_patch(
        "recipe.yaml",
        expected_sha256=read_res["sha256"],
        patch={"loop": {"max_attempts": 5}},
        validate=False,
    )
    assert conflict["status"] == "hash_conflict"
    assert conflict["current_sha256"] == patched["sha256"]

    run_dir = tmp_path / "run-out"
    _write_archive_run(run_dir)
    page = svc.report_read_records(str(run_dir))
    assert len(page["events"]) == 1
    assert page["events"][0]["record_id"] == "rec-1"


@pytest.mark.unit
def test_mcp_run_prepare_confirmation_gate_and_cas(tmp_path, monkeypatch):
    import corsi.mcp.tools as tools_mod

    recipe_path = tmp_path / "recipe.yaml"
    recipe_path.write_text("name: gated-demo\n", encoding="utf-8")
    dest_dir = tmp_path / "staging"

    fake_plan = {
        "name": "gated-demo",
        "kind": "workspace",
        "algorithm": {"strategy": "default", "preset": None, "maturity": "GA"},
        "orchestrator": {"use": "default", "operators": {}},
        "target": {"kind": "workspace"},
        "scope": {"editable": ["prompts/**", "Makefile"], "readonly": [], "scope_limit": "none"},
        "evaluation": {"benchmark": "dummy", "variant": None, "profile": None, "counts": None},
        "environment": {"execution": "local", "images": [], "broker_required": False},
        "model_and_budget": {
            "target_model": {},
            "worker_model": {},
            "loop": {"max_attempts": 5},
            "budget": {},
        },
        "provenance": {},
    }
    monkeypatch.setattr(tools_mod, "build_plan", lambda _path: fake_plan)

    called: list[Path] = []

    def fake_prepare(_path: Path, destination: Path, *, offline: bool = False) -> Path:
        called.append(destination)
        return destination / "recipe.yaml"

    monkeypatch.setattr(tools_mod, "prepare_experiment", fake_prepare)

    svc = CorsiMcpService(workspace_root=tmp_path, smoke_max_attempts=1)
    snap = svc.recipe_read("recipe.yaml")

    blocked = svc.run_prepare("recipe.yaml", str(dest_dir), confirmed=False)
    assert blocked["status"] == "confirmation_required"
    assert blocked["recipe_sha256"] == snap["sha256"]
    assert len(blocked["reasons"]) == 2
    assert not dest_dir.exists()
    assert not called

    conflict = svc.run_prepare("recipe.yaml", str(dest_dir), confirmed=True, confirmed_sha256="0" * 64)
    assert conflict["status"] == "hash_conflict"
    assert conflict["current_sha256"] == snap["sha256"]
    assert not called

    prepared = svc.run_prepare("recipe.yaml", str(dest_dir), confirmed=True, confirmed_sha256=snap["sha256"])
    assert prepared["status"] == "prepared"
    assert called == [dest_dir.resolve()]


@pytest.mark.unit
def test_mcp_workspace_root_blocks_path_escape(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    outside = tmp_path / "outside.yaml"
    outside.write_text("name: escape\n", encoding="utf-8")
    svc = CorsiMcpService(workspace_root=root)

    with pytest.raises(ValueError, match="escapes workspace_root"):
        svc.recipe_read("../outside.yaml")
    with pytest.raises(ValueError, match="escapes workspace_root"):
        svc.recipe_read(str(outside))


@pytest.mark.unit
def test_mcp_run_start_status_stop_and_cross_session_lookup(tmp_path, monkeypatch):
    import sys
    import time

    import corsi.mcp.tools as tools_mod

    recipe_path = tmp_path / "recipe.yaml"
    recipe_path.write_text("name: bg-demo\n", encoding="utf-8")
    dest_dir = tmp_path / "bg-run"
    fake_plan = {
        "name": "bg-demo",
        "kind": "workspace",
        "model_and_budget": {"loop": {"max_attempts": 1}},
        "scope": {"editable": ["prompts/**"]},
    }
    monkeypatch.setattr(tools_mod, "build_plan", lambda _path: fake_plan)
    monkeypatch.setattr(
        tools_mod,
        "prepare_experiment",
        lambda _path, destination, *, offline=False: (destination.mkdir(parents=True, exist_ok=True) or destination / "recipe.yaml"),
    )

    by_name = {spec.name: spec.side_effect for spec in CorsiMcpService.tool_specs()}
    assert by_name["run_start"] is ToolSideEffect.EXECUTE_RUN
    assert by_name["run_status"] is ToolSideEffect.READ_ONLY
    assert by_name["run_stop"] is ToolSideEffect.EXECUTE_RUN

    # 1. Fast completion + secret redaction + cross-session lookup
    svc_done = CorsiMcpService(
        workspace_root=tmp_path,
        run_command_builder=lambda _recipe, _dest: (
            sys.executable,
            "-c",
            "print('api_key=sk-secret-12345'); print('DONE_OK')",
        ),
    )
    started = svc_done.run_start("recipe.yaml", str(dest_dir))
    assert started["status"] == "started"
    run_id = started["run_id"]
    deadline = time.monotonic() + 5.0
    status = svc_done.run_status(run_id)
    while status["status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.05)
        status = svc_done.run_status(run_id)
    assert status["status"] == "completed"
    assert status["exit_code"] == 0
    assert "DONE_OK" in status["log_tail"]
    assert "sk-secret-12345" not in status["log_tail"]

    # Cross-session lookup through a fresh CorsiMcpService instance
    svc_other = CorsiMcpService(workspace_root=tmp_path)
    cross = svc_other.run_status(run_id, run_dir=str(dest_dir))
    assert cross["status"] == "completed"
    assert cross["exit_code"] == 0

    with pytest.raises(ValueError, match="escapes workspace_root"):
        svc_other.run_status(run_id, run_dir=str(tmp_path.parent))

    # 2. Graceful stop via SIGTERM
    dest_term = tmp_path / "term-run"
    svc_term = CorsiMcpService(
        workspace_root=tmp_path,
        run_command_builder=lambda _recipe, _dest: (sys.executable, "-c", "import time; time.sleep(30)"),
    )
    try:
        s2 = svc_term.run_start("recipe.yaml", str(dest_term))
        assert svc_term.run_status(s2["run_id"])["status"] == "running"
        stopped = svc_term.run_stop(s2["run_id"], timeout_sec=2.0)
        assert stopped["status"] == "stopped"
        assert svc_term.run_status(s2["run_id"])["status"] == "stopped"
    finally:
        svc_term.close()

    # 3. SIGKILL escalation when process ignores SIGTERM
    dest_kill = tmp_path / "kill-run"
    svc_kill = CorsiMcpService(
        workspace_root=tmp_path,
        run_command_builder=lambda _recipe, _dest: (
            sys.executable,
            "-c",
            "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)",
        ),
    )
    try:
        s3 = svc_kill.run_start("recipe.yaml", str(dest_kill))
        # Give child a moment to install SIG_IGN before sending SIGTERM
        time.sleep(0.15)
        stopped_k = svc_kill.run_stop(s3["run_id"], timeout_sec=0.2)
        assert stopped_k["status"] == "stopped"
        assert stopped_k["exit_code"] is not None
        assert stopped_k["exit_code"] != 0
    finally:
        svc_kill.close()


@pytest.mark.unit
def test_mcp_run_start_respects_cas_and_confirmation_gate(tmp_path, monkeypatch):
    import corsi.mcp.tools as tools_mod

    recipe_path = tmp_path / "recipe.yaml"
    recipe_path.write_text("name: gated\n", encoding="utf-8")
    monkeypatch.setattr(
        tools_mod,
        "build_plan",
        lambda _path: {
            "name": "gated",
            "kind": "workspace",
            "algorithm": {"strategy": "default", "preset": None, "maturity": "GA"},
            "orchestrator": {"use": "default", "operators": {}},
            "target": {"kind": "workspace"},
            "scope": {"editable": [], "readonly": [], "scope_limit": "none"},
            "evaluation": {"benchmark": "dummy", "variant": None, "profile": None, "counts": None},
            "environment": {"execution": "local", "images": [], "broker_required": False},
            "model_and_budget": {
                "target_model": {},
                "worker_model": {},
                "loop": {"max_attempts": 9},
                "budget": {},
            },
            "provenance": {},
        },
    )
    svc = CorsiMcpService(workspace_root=tmp_path, smoke_max_attempts=1)
    blocked = svc.run_start("recipe.yaml", str(tmp_path / "out"), confirmed=False)
    assert blocked["status"] == "confirmation_required"
    conflict = svc.run_start("recipe.yaml", str(tmp_path / "out"), confirmed=True, confirmed_sha256="0" * 64)
    assert conflict["status"] == "hash_conflict"
