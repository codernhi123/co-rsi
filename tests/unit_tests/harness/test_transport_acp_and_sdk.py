# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline tests for ACPTransport, sync headers, and metering preflight."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from corsi.contracts.acp import SpawnSpec, TransportInterruptedError
from corsi.harness.transport import (
    ACPTransport,
    build_workspace_sync_header,
    validate_metering_preflight,
)
from corsi.substrate.acp import AllowAllPermissionHandler

_WORKTREE_ROOT = Path(__file__).resolve().parents[3]

_TRANSPORT_SERVER_SCRIPT = """
import asyncio
import sys
from corsi.substrate.acp import ACPServer

class FakeTransportBackend:
    def __init__(self, mode):
        self.mode = mode
        self.count = 0

    async def new_session(self, cwd, mcp_servers):
        self.count += 1
        return f"tr-{self.count}"

    async def prompt(self, session_id, text, emit_update, request_permission):
        if self.mode == "tools":
            await emit_update({"sessionUpdate": "tool_call", "kind": "read", "title": "private-title"})
            await emit_update({"sessionUpdate": "tool_call_update", "status": "in_progress"})
            await emit_update({"sessionUpdate": "tool_call_update", "status": "completed", "rawOutput": "private-data"})
        if self.mode == "crash":
            await emit_update({"sessionUpdate": "tool_call", "title": "before_crash"})
            sys.exit(137)
        await emit_update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}})
        return {"stopReason": "end_turn"}

    async def cancel(self, session_id):
        return None

async def main():
    mode = sys.argv[1]
    await ACPServer(FakeTransportBackend(mode), agent_capabilities={"loadSession": True}).serve()

asyncio.run(main())
"""


def _server_spec(mode: str) -> SpawnSpec:
    return SpawnSpec(
        command=(sys.executable, "-u", "-c", _TRANSPORT_SERVER_SCRIPT, mode),
        env={"PYTHONPATH": str(_WORKTREE_ROOT)},
    )


@pytest.mark.unit
def test_acp_transport_produces_normalized_turn_result(tmp_path):
    async def scenario():
        acp_session = await ACPTransport().open_session(
            _server_spec("ok"),
            cwd=tmp_path,
            permission_handler=AllowAllPermissionHandler(),
        )
        try:
            acp_turn = await acp_session.prompt("ping")
            assert acp_turn.output_text == "ping"
            assert acp_turn.stop_reason == "end_turn"
            assert acp_turn.reported_usage is None
            assert acp_turn.events[0].step_id == "step-1"
            assert acp_turn.events[0].kind == "message"
        finally:
            await acp_session.close()

    asyncio.run(scenario())


@pytest.mark.unit
def test_continuous_session_sync_header_and_safe_to_resume_fail_closed(tmp_path):
    header = build_workspace_sync_header(
        parent_snapshot_id="snap-42",
        previous_accepted=False,
        changed_files=("src/a.py", "prompts/sys.md"),
    )
    assert "snap-42" in header
    assert "rejected/reverted" in header
    assert "src/a.py, prompts/sys.md" in header

    async def scenario():
        session = await ACPTransport(session_mode="continuous").open_session(
            _server_spec("ok"),
            cwd=tmp_path,
            permission_handler=AllowAllPermissionHandler(),
        )
        try:
            turn = await session.prompt(
                "fix bug",
                sync_state=("snap-42", False, ("src/a.py",)),
            )
            assert "[WORKSPACE_SYNC]" in turn.output_text
            assert "snap-42" in turn.output_text
        finally:
            await session.close()

        crash_session = await ACPTransport(session_mode="continuous").open_session(
            _server_spec("crash"),
            cwd=tmp_path,
            permission_handler=AllowAllPermissionHandler(),
        )
        try:
            with pytest.raises(TransportInterruptedError):
                await crash_session.prompt("boom")
            assert crash_session.safe_to_resume is False
            with pytest.raises(RuntimeError, match="safe_to_resume=False"):
                await crash_session.prompt("retry")
        finally:
            await crash_session.close()

    asyncio.run(scenario())


@pytest.mark.unit
def test_metering_preflight_blocks_non_gateway_rl_and_exact_usage():
    validate_metering_preflight(metering="gateway", capture_rl_trajectories=True, requires_usage=True)
    validate_metering_preflight(metering="external", capture_rl_trajectories=False, requires_usage=False)
    with pytest.raises(ValueError, match="capture_rl_trajectories"):
        validate_metering_preflight(metering="external", capture_rl_trajectories=True)
    with pytest.raises(ValueError, match="requires_usage"):
        validate_metering_preflight(metering="none", requires_usage=True)


@pytest.mark.unit
def test_tool_observations_follow_prompt_scope_without_payloads(tmp_path):
    from corsi.kernel.state.journal import Journal
    from corsi.report.records import events
    from corsi.substrate.storage.archive import Archive
    from corsi.substrate.storage.run_events import RunEvents, event_scope

    async def scenario():
        session = await ACPTransport().open_session(
            _server_spec("tools"), cwd=tmp_path, permission_handler=AllowAllPermissionHandler(),
        )
        try:
            archive = Archive(tmp_path, "run")
            Journal(archive).event("start", "attempt_started", attempt_id="start")
            service = RunEvents(archive)
            for call_id in ("first", "second"):
                received = []
                with event_scope(service, {"call_id": call_id}):
                    turn = await session.prompt("private-prompt", on_event=received.append)
                assert turn.output_text == "private-prompt"
                assert received[0].payload["title"] == "private-title"
                assert list(turn.events) == received
            rows = list(events(tmp_path, "observations"))
            assert [(row["call_id"], row["kind"]) for row in rows] == [
                (call, kind) for call in ("first", "second") for kind in ("agent_tool_started", "agent_tool_completed")
            ]
            assert rows[0]["tool_kind"] == "read"
            assert "private-" not in str(rows)
        finally:
            await session.close()

    asyncio.run(scenario())
