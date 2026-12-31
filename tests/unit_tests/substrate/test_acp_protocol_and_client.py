# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline unit tests for ACP JSON-RPC framing, client/server loopback, and cancellation."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from corsi.contracts.acp import (
    AgentEvent,
    ProtocolHandshakeError,
    SpawnSpec,
    TransportInterruptedError,
)
from corsi.substrate.acp import (
    ERR_INVALID_REQUEST,
    ACPClient,
    AllowAllPermissionHandler,
    JsonRpcError,
    SubprocessStdioStream,
    decode_line,
    encode_message,
    make_request,
)
from corsi.substrate.process.supervision import ExecutionUncertain

_FAKE_SERVER_SCRIPT = """
import asyncio
import json
import sys
from corsi.substrate.acp import ACPServer, encode_message

class FakeBackend:
    def __init__(self, mode):
        self.mode = mode
        self.cancelled = set()
        self.counter = 0

    async def new_session(self, cwd, mcp_servers):
        self.counter += 1
        return f"sess-{self.counter}"

    async def prompt(self, session_id, text, emit_update, request_permission):
        if self.mode == "permissions":
            outcomes = []
            options = [
                {"optionId": "reject-1", "name": "Reject", "kind": "reject_once"},
                {"optionId": "allow-1", "name": "Allow", "kind": "allow_once"},
            ]
            for fields in ({}, {"sideEffect": None}, {"sideEffect": "shell"}, {"sideEffect": "read_only"}):
                title = "recipe_read" if fields.get("sideEffect") == "read_only" else "run_shell"
                reply = await request_permission({"toolCall": {"title": title}, "options": options, **fields})
                out = reply["outcome"]
                outcomes.append(f"{out['outcome']}:{out.get('optionId', '')}")
            return {"stopReason": "end_turn", "outputText": ",".join(outcomes)}
        if self.mode == "tool_round":
            await emit_update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "checking"}})
            await emit_update({"sessionUpdate": "tool_call", "title": "status"})
            await emit_update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}})
            return {"stopReason": "end_turn", "outputText": text}
        if self.mode == "normal":
            sys.stdout.buffer.write(b"DEBUG stray stdout line before json\\n")
            sys.stdout.buffer.flush()
            await emit_update({"sessionUpdate": "thought", "content": {"type": "text", "text": "thinking"}})
            await emit_update({"sessionUpdate": "tool_call", "title": "read_file", "rawInput": {"path": "a.py"}})
            await emit_update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "done"}})
            return {"stopReason": "end_turn"}
        if self.mode == "anti_escape":
            # Directly invoke forbidden fs/* and terminal/* callbacks via raw stdout
            for rid, method, params in (
                ("esc-1", "fs/read_text_file", {"path": "/etc/passwd"}),
                ("esc-2", "terminal/create", {"command": "id"}),
                ("write", "fs/write_text_file", {"path": "code.txt", "content": "updated"}),
            ):
                sys.stdout.buffer.write(encode_message({"jsonrpc": "2.0", "id": rid, "method": method, "params": params}))
                sys.stdout.buffer.flush()
            await asyncio.sleep(0.15)
            await emit_update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "after-esc"}})
            return {"stopReason": "end_turn"}
        if self.mode == "crash":
            await emit_update({"sessionUpdate": "tool_call", "title": "step1"})
            await emit_update({"sessionUpdate": "tool_call", "title": "step2"})
            await asyncio.sleep(0.05)
            sys.exit(137)
        if self.mode == "slow_mutex":
            await asyncio.sleep(0.4)
            await emit_update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "finished"}})
            return {"stopReason": "end_turn"}
        if self.mode == "stubborn":
            # Ask permission and ignore cancellation
            task = asyncio.create_task(request_permission({"toolCall": {"title": "run_shell"}}))
            await asyncio.sleep(30)
            await task
            return {"stopReason": "end_turn"}
        if self.mode == "max_turns":
            for i in range(5):
                await emit_update({"sessionUpdate": "tool_call", "title": f"t-{i}"})
                await asyncio.sleep(0.05)
            return {"stopReason": "end_turn"}
        if self.mode == "polite_max_turns":
            self.cancelled.discard(session_id)
            if text == "second":
                await emit_update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "reused"}})
                return {"stopReason": "end_turn"}
            for i in range(5):
                if session_id in self.cancelled:
                    if text == "first":
                        return {"stopReason": "cancelled", "usage": {"input_tokens": 10, "output_tokens": 2}}
                    return {"stopReason": "cancelled"}
                await emit_update({"sessionUpdate": "tool_call", "title": f"t-{i}"})
                await asyncio.sleep(0.03)
            return {"stopReason": "end_turn"}
        if self.mode == "large_frame":
            blob = "x" * (200 * 1024)
            await emit_update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": blob}})
            return {"stopReason": "end_turn"}
        if self.mode == "noisy_stderr":
            sys.stderr.buffer.write(b"E" * (256 * 1024))
            sys.stderr.buffer.flush()
            await emit_update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "ok"}})
            return {"stopReason": "end_turn"}
        return {"stopReason": "end_turn"}

    async def cancel(self, session_id):
        self.cancelled.add(session_id)

async def main():
    mode = sys.argv[1]
    server = ACPServer(FakeBackend(mode), agent_capabilities={"loadSession": False})
    await server.serve()

asyncio.run(main())
"""


def _spawn_fake_server(mode: str, workdir: Path) -> SpawnSpec:
    return SpawnSpec(
        command=(sys.executable, "-u", "-c", _FAKE_SERVER_SCRIPT, mode),
        env={"PYTHONPATH": str(Path(__file__).resolve().parents[3]), "API_KEY": "sk-secret-env"},
    )


@pytest.mark.unit
def test_jsonrpc_codec_rejects_batching_and_null_id_and_strips_noise():
    kind, msg = decode_line(encode_message(make_request(1, "initialize", {"protocolVersion": 1})))
    assert kind == "message"
    assert msg["method"] == "initialize"

    assert decode_line(b"   \n") == ("empty", None)
    assert decode_line(b"DEBUG: not json\n") == ("noise", "DEBUG: not json")

    with pytest.raises(JsonRpcError) as batch_exc:
        decode_line(b'[{"jsonrpc":"2.0","id":1,"method":"ping"}]')
    assert batch_exc.value.code == ERR_INVALID_REQUEST

    with pytest.raises(JsonRpcError) as null_exc:
        decode_line(b'{"jsonrpc":"2.0","id":null,"method":"ping"}')
    assert null_exc.value.code == ERR_INVALID_REQUEST


@pytest.mark.unit
def test_unknown_permissions_are_cancelled_before_policy_dispatch(tmp_path):
    from corsi.application.interactive_host import FrontendPermissionHandler
    from corsi.contracts.acp import PermissionDecision, PermissionRequest, ToolSideEffect
    from corsi.substrate.acp import DenyAllPermissionHandler

    async def scenario():
        for handler, expected in (
            (
                DenyAllPermissionHandler(),
                "cancelled:,cancelled:,cancelled:,cancelled:",
            ),
            (
                FrontendPermissionHandler(on_confirm=lambda _card: PermissionDecision("selected", "allow-1")),
                "cancelled:,cancelled:,cancelled:,selected:allow_once",
            ),
            (
                AllowAllPermissionHandler(),
                "selected:allow-1,selected:allow-1,selected:allow-1,selected:allow-1",
            ),
        ):
            stream = await SubprocessStdioStream.spawn(_spawn_fake_server("permissions", tmp_path), cwd=tmp_path)
            client = ACPClient(stream, permission_handler=handler)
            try:
                await client.initialize()
                session = await client.new_session(tmp_path)
                turn = await client.prompt(session, "permissions")
                assert turn.output_text == expected
            finally:
                await client.close()

        req_always = PermissionRequest(
            "s1",
            1,
            "tool",
            side_effect=ToolSideEffect.UNKNOWN,
            raw_params={
                "options": [
                    {"optionId": "reject-1", "kind": "reject_once"},
                    {"optionId": "always-1", "kind": "allow_always"},
                ]
            },
        )
        decision = await AllowAllPermissionHandler().decide(req_always)
        assert decision.outcome == "selected"
        assert decision.option_id == "always-1"

        req_fallback = PermissionRequest(
            "s1",
            2,
            "tool",
            raw_params={"options": [{"optionId": "custom-0", "kind": "other"}]},
        )
        assert req_fallback.side_effect == ToolSideEffect.UNKNOWN
        assert (await AllowAllPermissionHandler().decide(req_fallback)).option_id == "custom-0"

    asyncio.run(scenario())


@pytest.mark.unit
def test_acp_final_output_supersedes_tool_round_narration(tmp_path):
    async def scenario():
        stream = await SubprocessStdioStream.spawn(_spawn_fake_server("tool_round", tmp_path), cwd=tmp_path)
        client = ACPClient(stream)
        try:
            await client.initialize()
            session = await client.new_session(tmp_path)
            for answer in ("done", ""):
                turn = await client.prompt(session, answer)
                assert turn.output_text == answer
        finally:
            await client.close()

    asyncio.run(scenario())


@pytest.mark.unit
def test_acp_loopback_streams_events_redacts_wire_log_and_strips_noise(tmp_path):
    async def scenario():
        wire_log = tmp_path / "acp-wire.jsonl"
        stream = await SubprocessStdioStream.spawn(_spawn_fake_server("normal", tmp_path), cwd=tmp_path)
        client = ACPClient(stream, permission_handler=AllowAllPermissionHandler(), wire_log_path=wire_log)
        try:
            init_res = await client.initialize()
            assert init_res["protocolVersion"] == 1
            session_id = await client.new_session(tmp_path)
            assert session_id == "sess-1"
            seen: list[AgentEvent] = []
            turn = await client.prompt(session_id, "hello", on_event=seen.append)
            assert turn.stop_reason == "end_turn"
            assert turn.output_text == "done"
            assert turn.reported_usage is None
            kinds = [e.kind for e in turn.events]
            assert "warning" in kinds
            assert "thought" in kinds
            assert "tool_call" in kinds
            assert "message" in kinds
            step_ids = [e.step_id for e in turn.events if e.step_id]
            assert len(step_ids) == len(set(step_ids))
            assert seen == list(turn.events)

            raw_lines = [json.loads(line) for line in wire_log.read_text(encoding="utf-8").splitlines()]
            assert any(rec["direction"] == "out" for rec in raw_lines)
            assert any(rec["direction"] == "in" for rec in raw_lines)
            assert any(rec["direction"] == "in_noise" for rec in raw_lines)
            assert "sk-secret-env" not in wire_log.read_text(encoding="utf-8")
        finally:
            await client.close()

    asyncio.run(scenario())


@pytest.mark.unit
@pytest.mark.parametrize("enabled", [False, True])
def test_acp_anti_escape_rejects_fs_and_terminal_callbacks(tmp_path, enabled):
    async def scenario():
        wire_log = tmp_path / "anti-escape.jsonl"
        stream = await SubprocessStdioStream.spawn(_spawn_fake_server("anti_escape", tmp_path), cwd=tmp_path)
        client = ACPClient(stream, wire_log_path=wire_log, repository=tmp_path if enabled else None)
        try:
            await client.initialize()
            session_id = await client.new_session(tmp_path)
            turn = await client.prompt(session_id, "try escape")
            assert turn.output_text == "after-esc"
            records = [json.loads(line) for line in wire_log.read_text(encoding="utf-8").splitlines()]
            errors = [
                rec["payload"]
                for rec in records
                if rec["direction"] == "out" and "error" in rec["payload"]
            ]
            error_ids = {err["id"]: err["error"]["code"] for err in errors}
            if enabled:
                assert error_ids == {"esc-1": -32602, "esc-2": -32601}
                assert (tmp_path / "code.txt").read_text() == "updated"
            else:
                assert error_ids == {"esc-1": -32601, "esc-2": -32601, "write": -32601}
                assert not (tmp_path / "code.txt").exists()
        finally:
            await client.close()

    asyncio.run(scenario())


@pytest.mark.unit
def test_acp_single_session_mutex_rejects_concurrent_prompt(tmp_path):
    async def scenario():
        stream = await SubprocessStdioStream.spawn(_spawn_fake_server("slow_mutex", tmp_path), cwd=tmp_path)
        client = ACPClient(stream)
        try:
            await client.initialize()
            session_id = await client.new_session(tmp_path)
            first = asyncio.create_task(client.prompt(session_id, "first"))
            await asyncio.sleep(0.05)
            with pytest.raises(RuntimeError, match="already has an active prompt"):
                await client.prompt(session_id, "second")
            turn = await first
            assert turn.output_text == "finished"
        finally:
            await client.close()

    asyncio.run(scenario())


@pytest.mark.unit
def test_acp_crash_mid_turn_preserves_partial_events_and_wire_log(tmp_path):
    async def scenario():
        wire_log = tmp_path / "crash.jsonl"
        stream = await SubprocessStdioStream.spawn(_spawn_fake_server("crash", tmp_path), cwd=tmp_path)
        client = ACPClient(stream, wire_log_path=wire_log)
        try:
            await client.initialize()
            session_id = await client.new_session(tmp_path)
            with pytest.raises(TransportInterruptedError) as exc_info:
                await client.prompt(session_id, "boom")
            tool_events = [ev for ev in exc_info.value.partial_events if ev.kind == "tool_call"]
            assert len(tool_events) == 2
            wire_text = wire_log.read_text(encoding="utf-8")
            assert "step1" in wire_text
            assert "step2" in wire_text
        finally:
            await client.close()

    asyncio.run(scenario())


@pytest.mark.unit
def test_acp_four_step_cancel_kills_stubborn_process_and_reports_uncertain(tmp_path, monkeypatch):
    async def scenario_kill():
        wire_log = tmp_path / "cancel.jsonl"
        stream = await SubprocessStdioStream.spawn(_spawn_fake_server("stubborn", tmp_path), cwd=tmp_path)
        client = ACPClient(stream, wire_log_path=wire_log)
        try:
            await client.initialize()
            session_id = await client.new_session(tmp_path)
            task = asyncio.create_task(client.prompt(session_id, "hang"))
            await asyncio.sleep(0.15)
            await client.cancel(session_id, grace_timeout_sec=0.1)
            assert stream.returncode is not None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            wire_text = wire_log.read_text(encoding="utf-8")
            assert "session/cancel" in wire_text
            assert "cancelled" in wire_text
        finally:
            await client.close()

    asyncio.run(scenario_kill())

    import corsi.substrate.acp.stdio as stdio_mod

    async def scenario_uncertain():
        stream = await SubprocessStdioStream.spawn(_spawn_fake_server("stubborn", tmp_path), cwd=tmp_path)
        try:
            with monkeypatch.context() as patch:
                patch.setattr(stdio_mod, "process_alive", lambda _pid: True)
                with pytest.raises(ExecutionUncertain):
                    await stream.terminate_process_group(grace_timeout_sec=0.05, verify_timeout_sec=0.05)
        finally:
            await stream.close()

    asyncio.run(scenario_uncertain())


@pytest.mark.unit
def test_terminate_process_group_polls_transient_teardown(tmp_path, monkeypatch):
    import corsi.substrate.acp.stdio as stdio_mod

    checks = {"count": 0}

    def _transient_alive(_pid: int) -> bool:
        checks["count"] += 1
        return checks["count"] < 3

    monkeypatch.setattr(stdio_mod, "process_alive", _transient_alive)
    monkeypatch.setattr(stdio_mod.os, "killpg", lambda _pid, _sig: (_ for _ in ()).throw(ProcessLookupError()))

    async def scenario():
        stream = await SubprocessStdioStream.spawn(_spawn_fake_server("stubborn", tmp_path), cwd=tmp_path)
        try:
            await stream.terminate_process_group(grace_timeout_sec=0.05, verify_timeout_sec=0.5)
            assert checks["count"] >= 3
        finally:
            await stream.close()

    asyncio.run(scenario())


@pytest.mark.unit
def test_acp_initialize_eof_raises_handshake_error(tmp_path):
    async def scenario():
        spec = SpawnSpec(command=(sys.executable, "-c", "print('only noise')"))
        stream = await SubprocessStdioStream.spawn(spec, cwd=tmp_path)
        client = ACPClient(stream)
        try:
            with pytest.raises(ProtocolHandshakeError):
                await client.initialize(timeout_sec=2.0)
        finally:
            await client.close()

    asyncio.run(scenario())


@pytest.mark.unit
def test_acp_wire_logger_redacts_nested_secrets(tmp_path):
    from corsi.substrate.acp.stdio import WireLogger

    log_path = tmp_path / "nested.jsonl"
    logger = WireLogger(log_path)
    logger.log("out", {"env": {"api_key": "sk-123", "nested": [{"token": "tok-456"}]}, "ok": "yes"})
    logger.close()
    text = log_path.read_text(encoding="utf-8")
    assert "sk-123" not in text
    assert "tok-456" not in text
    assert "yes" in text


@pytest.mark.unit
def test_acp_polite_max_turns_settles_quickly_and_reuses_process(tmp_path):
    import time

    async def scenario():
        stream = await SubprocessStdioStream.spawn(_spawn_fake_server("polite_max_turns", tmp_path), cwd=tmp_path)
        client = ACPClient(stream)
        try:
            await client.initialize()
            session_id = await client.new_session(tmp_path)
            started = time.monotonic()
            turn1 = await client.prompt(session_id, "first", max_turns=2)
            elapsed = time.monotonic() - started
            assert turn1.stop_reason == "max_turns"
            assert turn1.reported_usage == {"input_tokens": 10, "output_tokens": 2}
            assert elapsed < 1.5
            assert stream.returncode is None

            missing = await client.prompt(session_id, "no receipt", max_turns=1)
            assert missing.stop_reason == "max_turns"
            assert missing.reported_usage is None

            started_tool = asyncio.Event()
            pending = asyncio.create_task(
                client.prompt(session_id, "first", on_event=lambda event: started_tool.set(), max_turns=10)
            )
            await asyncio.wait_for(started_tool.wait(), timeout=2)
            await client.cancel(session_id, close_session=False)
            cancelled = await pending
            assert cancelled.stop_reason == "cancelled"
            assert cancelled.reported_usage == turn1.reported_usage

            turn2 = await client.prompt(session_id, "second")
            assert turn2.stop_reason == "end_turn"
            assert turn2.output_text == "reused"
        finally:
            await client.close()

    asyncio.run(scenario())


@pytest.mark.unit
def test_acp_large_frame_and_heavy_stderr_do_not_deadlock(tmp_path):
    async def scenario():
        stream = await SubprocessStdioStream.spawn(_spawn_fake_server("large_frame", tmp_path), cwd=tmp_path)
        client = ACPClient(stream)
        try:
            await client.initialize()
            sid = await client.new_session(tmp_path)
            turn = await client.prompt(sid, "big", timeout_sec=5.0)
            assert len(turn.output_text) == 200 * 1024
        finally:
            await client.close()

        err_stream = await SubprocessStdioStream.spawn(_spawn_fake_server("noisy_stderr", tmp_path), cwd=tmp_path)
        err_client = ACPClient(err_stream)
        try:
            await err_client.initialize()
            sid = await err_client.new_session(tmp_path)
            turn = await err_client.prompt(sid, "stderr", timeout_sec=5.0)
            assert turn.output_text == "ok"
            assert "EEE" in err_stream.stderr_tail
        finally:
            await err_client.close()

    asyncio.run(scenario())


@pytest.mark.unit
def test_acp_server_rejects_duplicate_active_prompt(tmp_path):
    async def scenario():
        stream = await SubprocessStdioStream.spawn(_spawn_fake_server("slow_mutex", tmp_path), cwd=tmp_path)
        client = ACPClient(stream)
        try:
            await client.initialize()
            sid = await client.new_session(tmp_path)
            first = asyncio.create_task(client._request("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "a"}]}))
            await asyncio.sleep(0.05)
            with pytest.raises(JsonRpcError) as exc_info:
                await client._request("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "b"}]})
            assert exc_info.value.code == ERR_INVALID_REQUEST
            res = await first
            assert res["stopReason"] == "end_turn"
        finally:
            await client.close()

    asyncio.run(scenario())
