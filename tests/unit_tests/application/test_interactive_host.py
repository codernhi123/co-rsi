# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline tests for InteractiveHost and LabInteractiveController dual-mode convergence."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from corsi.application.interactive_host import (
    ConfirmationCard,
    FrontendPermissionHandler,
    InteractiveHost,
)
from corsi.contracts.acp import PermissionDecision, PermissionRequest, SpawnSpec, ToolSideEffect
from corsi.lab import LabInteractiveController

_WORKTREE_ROOT = Path(__file__).resolve().parents[3]

_MOCK_AGENT_SCRIPT = """
import asyncio
import sys
from pathlib import Path
from corsi.substrate.acp import ACPServer

class MockAgent:
    def __init__(self, label, recipe_path):
        self.label = label
        self.recipe_path = Path(recipe_path) if recipe_path else None
        self.count = 0

    async def new_session(self, cwd, mcp_servers):
        self.count += 1
        return f"{self.label}-sess-{self.count}"

    async def prompt(self, session_id, text, emit_update, request_permission):
        if text == "edit_disk" and self.recipe_path is not None:
            raw = self.recipe_path.read_text(encoding="utf-8")
            self.recipe_path.write_text(raw.replace("max_attempts: 1", "max_attempts: 7"), encoding="utf-8")
        if text == "ask_run":
            resp = await request_permission({
                "toolCall": {"title": "run_prepare", "rawInput": {"path": "recipe.yaml"}},
                "sideEffect": "execute_run",
            })
            outcome = resp.get("outcome", {})
            status = "approved" if outcome.get("outcome") == "selected" else f"denied:{outcome.get('reason', '')}"
            await emit_update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": status}})
            return {"stopReason": "end_turn"}
        msg = f"{self.label}:{session_id}:{text}"
        await emit_update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": msg}})
        return {"stopReason": "end_turn"}

    async def cancel(self, session_id):
        return None

async def main():
    label = sys.argv[1]
    recipe_path = sys.argv[2] if len(sys.argv) > 2 else ""
    await ACPServer(MockAgent(label, recipe_path)).serve()

asyncio.run(main())
"""


def _mock_spec(label: str, recipe_path: Path | None = None) -> SpawnSpec:
    args = [sys.executable, "-u", "-c", _MOCK_AGENT_SCRIPT, label]
    if recipe_path is not None:
        args.append(str(recipe_path))
    return SpawnSpec(command=tuple(args), env={"PYTHONPATH": str(_WORKTREE_ROOT)})


def _write_archive(run_dir: Path) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "manifest.json").write_text(json.dumps({"run_id": "run-handoff-1"}), encoding="utf-8")
    row = {"event": {"run_id": "run-handoff-1", "record_id": "ev-1", "type": "step"}}
    (run_dir / "archive.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")


@pytest.mark.unit
def test_frontend_permission_handler_single_card_approve_and_reject(tmp_path):
    cards: list[ConfirmationCard] = []

    def approve(card: ConfirmationCard) -> PermissionDecision:
        cards.append(card)
        return PermissionDecision(outcome="selected", option_id="allow_once")

    handler = FrontendPermissionHandler(on_confirm=approve)

    async def scenario():
        ro = PermissionRequest("s1", 1, "recipe_read", side_effect=ToolSideEffect.READ_ONLY)
        wc = PermissionRequest("s1", 2, "recipe_patch", side_effect=ToolSideEffect.WRITE_CONFIG)
        ex = PermissionRequest("s1", 3, "run_prepare", side_effect=ToolSideEffect.EXECUTE_RUN)
        assert (await handler.decide(ro)).outcome == "selected"
        assert (await handler.decide(wc)).outcome == "selected"
        assert not cards
        assert (await handler.decide(ex)).outcome == "selected"
        assert len(cards) == 1

    asyncio.run(scenario())


@pytest.mark.unit
def test_interactive_host_dual_mode_cas_and_disk_sync(tmp_path):
    recipe = tmp_path / "recipe.yaml"
    recipe.write_text(
        "name: dual-mode\ntarget:\n  kind: workspace\n  source: ./seed\nloop:\n  max_attempts: 1\n",
        encoding="utf-8",
    )
    controller = LabInteractiveController(tmp_path)
    initial = controller.attach_recipe(recipe)

    # UI manual edit advances sha256.
    updated = controller.save_recipe_from_ui(
        expected_sha256=initial.sha256,
        patch={"name": "dual-mode-ui"},
        validate=False,
    )
    assert updated["status"] == "updated"

    # Stale CAS returns hash_conflict preserving UI edit.
    conflict = controller.save_recipe_from_ui(
        expected_sha256=initial.sha256,
        patch={"name": "stale-overwrite"},
        validate=False,
    )
    assert conflict["status"] == "hash_conflict"
    assert conflict["current_sha256"] == updated["sha256"]

    # External agent disk write is detected after send_turn.
    async def scenario():
        await controller.start(_mock_spec("agentA", recipe), inject_corsi_mcp=False)
        try:
            turn = await controller.send_turn("edit_disk")
            assert turn["recipe_changed"] is True
            assert "max_attempts: 7" in controller.read_recipe()["content"]
        finally:
            await controller.close()

    asyncio.run(scenario())


@pytest.mark.unit
def test_interactive_host_switch_backend_preserves_run_id_and_reject_feedback(tmp_path):
    run_dir = tmp_path / "run-out"
    _write_archive(run_dir)
    decisions = iter(
        [
            PermissionDecision(outcome="cancelled", reason="Budget too high"),
            PermissionDecision(outcome="selected", option_id="allow_once"),
        ]
    )
    cards: list[ConfirmationCard] = []

    def confirm(card: ConfirmationCard) -> PermissionDecision:
        cards.append(card)
        return next(decisions)

    host = InteractiveHost(on_confirm=confirm, inherit_env=False)
    controller = LabInteractiveController(tmp_path, on_confirm=confirm)
    controller.host.set_active_run("run-handoff-1")

    async def scenario():
        s1 = await controller.start(_mock_spec("lite"), inject_corsi_mcp=False)
        try:
            denied = await controller.send_turn("ask_run")
            assert denied["output_text"] == "denied:Budget too high"

            s2 = await controller.switch_harness(_mock_spec("codex"), inject_corsi_mcp=False)
            assert s2 != s1
            assert controller.active_run_id == "run-handoff-1"
            approved = await controller.send_turn("ask_run")
            assert approved["output_text"] == "approved"
            assert len(cards) == 2

            records = controller.get_run_records(run_dir)
            assert records["events"][0]["record_id"] == "ev-1"
        finally:
            await controller.close()
            await host.close()

    asyncio.run(scenario())
