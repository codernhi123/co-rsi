# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline unit tests for the top-level corsi/mcp/ entry shell."""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
from pathlib import Path

import pytest

from corsi.contracts.acp import ToolSideEffect
from corsi.mcp import CorsiMcpService, build_mcp_server
from tests.support.paths import PROJECT

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("CORSI_HOME", str(tmp_path / "private"))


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


def test_mcp_tool_specs_and_fastmcp_registration():
    specs = CorsiMcpService.tool_specs()
    by_name = {spec.name: spec.side_effect for spec in specs}
    assert by_name["catalog_list_examples"] is ToolSideEffect.READ_ONLY
    assert by_name["recipe_read"] is ToolSideEffect.READ_ONLY
    assert by_name["recipe_plan"] is ToolSideEffect.READ_ONLY
    assert by_name["doctor_check"] is ToolSideEffect.READ_ONLY
    assert by_name["report_read_records"] is ToolSideEffect.READ_ONLY
    assert by_name["recipe_patch"] is ToolSideEffect.WRITE_CONFIG
    assert by_name["run_prepare"] is ToolSideEffect.READ_ONLY
    assert by_name["run_status"] is ToolSideEffect.READ_ONLY
    for tool in ("run_start", "run_stop", "run_resume"):
        assert by_name[tool] is ToolSideEffect.WRITE_CONFIG
    assert ToolSideEffect.EXECUTE_RUN not in by_name.values()

    server = build_mcp_server()
    assert server.name == "corsi-mcp"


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


@pytest.mark.parametrize("absolute", [True, False])
def test_official_receipt_matches_only_its_own_archive(tmp_path, monkeypatch, absolute):
    from corsi.application.assistant_store import official_workspace

    monkeypatch.setenv("CORSI_HOME", str(tmp_path))
    root = official_workspace()
    root.mkdir(parents=True)
    shutil.copyfile(PROJECT / "examples/hello_world/recipe.yaml", root / "recipe.yaml")
    service = CorsiMcpService(workspace_root=root)
    preview = service.run_prepare("recipe.yaml", "trial")
    destination = str(tmp_path / "runs/trial")
    assert preview["destination"] == destination
    card = service.run_start("recipe.yaml", "local_runs/trial")
    path = destination if absolute else "local_runs/trial"
    assert service.run_status(card["run_id"], run_dir=path)["destination"] == destination
    with pytest.raises(ValueError):
        service.run_status(card["run_id"], run_dir=str(tmp_path / "runs/other"))
    with pytest.raises(ValueError):
        CorsiMcpService(workspace_root=tmp_path / "local").run_status(card["run_id"], run_dir=destination)


@pytest.mark.parametrize("method", ["run_prepare", "run_start"])
def test_preview_cas_and_pending_even_below_threshold(tmp_path, method):
    source = tmp_path / "recipe.yaml"
    shutil.copyfile(PROJECT / "examples/hello_world/recipe.yaml", source)
    service = CorsiMcpService(workspace_root=tmp_path, smoke_max_attempts=100)
    preview = service.run_prepare("recipe.yaml", "trial")
    assert preview["status"] == "preview" and preview["requires_approval"]
    assert len(preview["plan"]) == 8 and not preview["reasons"]
    assert not (tmp_path / "local_runs").exists()
    assert service.run_start("recipe.yaml", "trial", expected_sha256="stale")["status"] == "hash_conflict"
    with pytest.raises(TypeError):
        getattr(service, method)("recipe.yaml", "trial", confirmed=True, confirmed_sha256=preview["recipe_sha256"])
    card = service.run_start("recipe.yaml", "local_runs/trial", expected_sha256=preview["recipe_sha256"])
    assert card["status"] == "pending" and not card["executed"]
    assert not (tmp_path / "local_runs/trial").exists()
    service.close()
    new = CorsiMcpService(workspace_root=tmp_path)
    assert new.run_status(card["run_id"])["status"] == "pending"
    with pytest.raises(ValueError):
        new.run_stop(card["run_id"])
    with pytest.raises(ValueError):
        new.run_status(card["run_id"], run_dir="local_runs/other")
    source.write_text("name: changed", encoding="utf-8")
    assert new.run_status(card["run_id"])["status"] == "superseded"
    assert not (tmp_path / "local_runs/trial").exists()


@pytest.mark.parametrize(
    "name",
    [
        "local_runs/.rsi_lab/jobs.json",
        "local_runs/demo/input/recipe.yaml",
        "private/config/model.yaml",
        ".env",
    ],
)
def test_user_root_and_managed_receipts_cannot_be_rewritten(tmp_path, monkeypatch, name):
    monkeypatch.chdir(tmp_path)
    service = CorsiMcpService()
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("name: protected", encoding="utf-8")
    with pytest.raises(ValueError):
        service.recipe_read(name)
    with pytest.raises(ValueError):
        service.recipe_patch(name, expected_sha256="", content="name: changed", validate=False)
    with pytest.raises(ValueError, match="escapes workspace_root"):
        service.recipe_read("../outside.yaml")


def test_workspace_recipe_is_proposed_and_pinned(tmp_path):
    from corsi.application.assistant_store import AssistantStore

    source = tmp_path / "recipe.yaml"
    shutil.copyfile(PROJECT / "examples/kitchen_coop/recipe-container.yaml", source)
    service = CorsiMcpService(workspace_root=tmp_path)
    proposed = service.run_start("recipe.yaml", "example")
    thread = proposed["run_id"]
    card = AssistantStore(tmp_path).latest_proposal(thread)
    assert card["plan_summary"]["sections"]["target"]["kind"] == "workspace"
    assert card["requires_host_auth_ack"]
    assert card["status"] == "pending"
    assert not (tmp_path / "local_runs/example").exists()
    sibling = tmp_path / "sibling"
    sibling.mkdir()
    with pytest.raises(ValueError):
        CorsiMcpService(workspace_root=sibling).run_status(thread)
    directory = tmp_path / "local_runs/.rsi_lab/experiment-assistant" / thread
    (directory / "draft.yaml").write_text("name: changed", encoding="utf-8")
    assert service.run_status(thread)["status"] == "superseded"


def test_literal_credentials_are_not_returned_to_the_mcp_caller(tmp_path):
    service = CorsiMcpService(workspace_root=tmp_path)
    path = tmp_path / "recipe.yaml"
    path.write_text("target:\n  api_key: secret-value\n", encoding="utf-8")
    with pytest.raises(ValueError) as error:
        service.recipe_read("recipe.yaml")
    assert "secret-value" not in str(error.value)


def test_legacy_run_is_read_only_redacted_and_never_signalled(tmp_path):
    service = CorsiMcpService(workspace_root=tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    receipt = legacy / "mcp-run.json"
    receipt.write_text(json.dumps(dict(run_id="legacy", exit_code=0)), encoding="utf-8")
    (legacy / "mcp-run.log").write_text("api_key=sk-secret-12345\nDONE_OK", encoding="utf-8")
    result = service.run_status("legacy", run_dir="legacy")
    assert result["status"] == "completed" and result["read_only"]
    assert "sk-secret" not in result["log_tail"] and "DONE_OK" in result["log_tail"]
    receipt.write_text(json.dumps(dict(run_id="legacy", pid=1)), encoding="utf-8")
    assert service.run_status("legacy", run_dir="legacy")["status"] == "unknown"
    with pytest.raises(ValueError):
        service.run_stop("legacy", run_dir="legacy")


def test_liteagent_discovers_proposal_permissions_in_stdio(tmp_path):
    from corsi.harness.liteagent.mcp_client import McpToolBridge

    async def connect():
        bridge = McpToolBridge()
        spec = dict(
            name="corsi-mcp", command=sys.executable, args=["-m", "corsi.mcp", "--workspace-root", str(tmp_path)]
        )
        try:
            tools = await bridge.connect_servers([spec])
            return {item.name: item.side_effect for item in tools}
        finally:
            await bridge.close()

    effects = asyncio.run(connect())
    assert effects["run_prepare"] == "read_only"
    for action in ("run_start", "run_stop", "run_resume"):
        assert effects[action] == "write_config"


@pytest.mark.unit
def test_mcp_recipe_plan_uses_preview_plan_isolated(tmp_path, monkeypatch):
    import corsi.mcp.tools as tools_mod

    recipe_path = tmp_path / "recipe.yaml"
    recipe_path.write_text("name: isolated-plan\n", encoding="utf-8")
    fake_plan = {
        "name": "isolated-plan",
        "kind": "agent",
        "algorithm": {"strategy": "default", "preset": None, "maturity": "GA"},
        "orchestrator": {"use": "default", "operators": {}},
        "target": {"kind": "agent", "backend": "local", "resources": None},
        "scope": {"editable": ["prompts/**"], "readonly": [], "scope_limit": "none"},
        "evaluation": {"benchmark": "dummy", "variant": None, "profile": None, "counts": None},
        "environment": {"execution": "process", "images": [], "broker_required": False},
        "model_and_budget": {
            "target_model": {},
            "worker_model": {},
            "loop": {"max_attempts": 1},
            "budget": {},
        },
        "provenance": {},
    }
    captured_paths: list[Path] = []

    def fake_preview(path: Path, **_kwargs):
        captured_paths.append(path)
        return {"plan": fake_plan, "config_sha256": "abc123", "warnings": ["w1"]}

    def fail_build_plan(_path):
        raise AssertionError("recipe_plan must not call in-process build_plan")

    monkeypatch.setattr(tools_mod, "preview_plan_isolated", fake_preview)
    monkeypatch.setattr("corsi.application.plan.build_plan", fail_build_plan)

    svc = CorsiMcpService(workspace_root=tmp_path)
    result = svc.recipe_plan("recipe.yaml")
    assert captured_paths == [recipe_path.resolve()]
    assert result["plan"] == tools_mod.review_sections(fake_plan)
    assert result["config_sha256"] == "abc123"
    assert result["warnings"] == ["w1"]
    assert "Plan: isolated-plan" in result["summary_text"]
