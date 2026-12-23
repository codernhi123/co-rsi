# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import asyncio
import json
import threading

import pytest

from corsi.adapters.benchmark.games.werewolf.context.game.codex_conversation import CodexConversation
from tests.support.codex_provider import events, provider

pytest.importorskip("openai_codex")


def test_official_codex_thread_continues_history_without_player_tools(tmp_path):
    async def scenario(url, requests):
        model = dict(api_key="fixture", base_url=url, model_name="gpt-5.1", max_tokens=None)
        one = CodexConversation(model, "You are a game player, not a code editor.", tmp_path / "one")
        two = CodexConversation(model, "You are another game player.", tmp_path / "two")
        try:
            await one.ask("PRIVATE-SEAT-ONE", 30)
            identity = one.session_id
            process = one.sdk._client._sync._proc
            await one.ask("FOLLOW-UP-ONE", 30)
            assert one.session_id == identity
            await two.ask("PRIVATE-SEAT-TWO", 30)
            bodies = [body for path, body in requests if path.endswith("/responses")]
            assert len(bodies) == 3
            assert "PRIVATE-SEAT-ONE" in json.dumps(bodies[1]["input"])
            assert "FIRST-ANSWER" in json.dumps(bodies[1]["input"])
            assert "PRIVATE-SEAT-ONE" not in json.dumps(bodies[2]["input"])
            assert all(not body.get("tools") for body in bodies)
            assert all(body.get("tool_choice") == "none" for body in bodies)
            assert all("max_output_tokens" not in body for body in bodies)
            assert one.session_id != two.session_id
        finally:
            await one.close()
            await two.close()
        assert process.poll() is not None
        with pytest.raises(RuntimeError, match="closed"):
            await one.ask("NO-MORE", 30)

    with provider([events("FIRST-ANSWER"), events("SECOND-ANSWER"), events("OTHER-ANSWER")]) as (url, requests):
        asyncio.run(scenario(url, requests))


def test_official_codex_blocks_unsolicited_model_tools_and_never_resets(tmp_path):
    async def scenario(url, requests):
        model = dict(api_key="fixture", base_url=url, model_name="gpt-5.1", max_tokens=None)
        session = CodexConversation(model, "Reply with text only.", tmp_path / "blocked")
        marker = session.workspace / "forbidden.txt"
        try:
            with pytest.raises(RuntimeError):
                await session.ask("Only reply with text.", 30)
            assert session.failed and not marker.exists()
            assert len(requests) == 1
            with pytest.raises(RuntimeError, match="failed"):
                await session.ask("Do not reset.", 30)
            assert len(requests) == 1
        finally:
            await session.close()

    with provider([events(call=("exec_command", dict(cmd="touch forbidden.txt")))]) as (url, requests):
        asyncio.run(scenario(url, requests))


def test_official_codex_cancel_closes_native_process_and_transport(tmp_path):
    started, release = threading.Event(), threading.Event()

    def delayed(handler):
        started.set()
        release.wait(5)
        try:
            raw = events("late answer")
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Content-Length", str(len(raw)))
            handler.end_headers()
            handler.wfile.write(raw)
        except OSError:
            pass

    async def scenario(url, requests):
        session = CodexConversation(
            dict(api_key="fixture", base_url=url, model_name="gpt-5.1"), "Reply with text only.", tmp_path / "cancel"
        )
        try:
            await session.ask("First turn.", 30)
            process = session.sdk._client._sync._proc
            task = asyncio.create_task(session.ask("Wait for response.", 30))
            assert await asyncio.to_thread(started.wait, 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert session.failed and process.poll() is not None
            assert session.gateway.idle.is_set() and not session.server_thread.is_alive()
            with pytest.raises(RuntimeError, match="failed"):
                await session.ask("No restart.", 30)
            assert len(requests) == 2
        finally:
            release.set()
            await session.close()

    with provider([events("ready"), delayed]) as (url, requests):
        asyncio.run(scenario(url, requests))
