# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import asyncio
import json

import pytest

from corsi.adapters.benchmark.games.werewolf.context.game.conversation import Conversation
from corsi.adapters.benchmark.games.werewolf.context.game.harness import runtime_fingerprint
from corsi.adapters.benchmark.games.werewolf.context.game.liteagent_conversation import (
    LiteAgentConversation,
)
from tests.support.liteagent_http import provider


def test_native_conversations_keep_history_and_isolate_owners(tmp_path):
    async def scenario(model, requests):
        first = Conversation("liteagent", "First player", tmp_path / "first", model)
        second = Conversation("liteagent", "Second player", tmp_path / "second", model)
        await first.ask("PRIVATE-FIRST-OWNER", timeout=30)
        _, resumed = await first.ask("NEXT-TURN", timeout=30)
        _, other = await second.ask("SECOND-OWNER", timeout=30)
        assert resumed["session_id"] == first.session_id
        assert resumed["sequence"] == 2 and resumed["resumed"]
        assert other["sequence"] == 1 and not other["resumed"]
        assert resumed["session_owner"] != other["session_owner"]
        assert runtime_fingerprint().keys() >= {
            "liteagent_conversation.py",
            "codex_conversation.py",
            "codex_text_gateway.py",
        }
        assert first.session_id != second.session_id
        assert any(m.get("content") == "PRIVATE-FIRST-OWNER" for m in requests[1]["messages"])
        assert any(m.get("role") == "assistant" and m.get("content") == "42" for m in requests[1]["messages"])
        assert all(m.get("content") != "PRIVATE-FIRST-OWNER" for m in requests[2]["messages"])
        await first.close()
        with pytest.raises(RuntimeError, match="closed"):
            await first.ask("AFTER-CLOSE", timeout=30)
        await second.close()
        assert len(requests) == 3
        saved = json.loads((tmp_path / "first" / "mini-session" / "conversation.json").read_text())
        assert saved["closed"] and not saved["failed"] and saved["sequence"] == 2
        assert [m["content"] for m in saved["messages"]] == ["PRIVATE-FIRST-OWNER", "42", "NEXT-TURN", "42"]

    with provider() as (model, requests):
        asyncio.run(scenario(model, requests))


def test_cancelled_conversation_never_silently_starts_another_session(tmp_path, monkeypatch):
    from corsi.adapters.benchmark.games.werewolf.context.game import liteagent_conversation

    calls = []

    class CancelledAgent:
        def __init__(self, *args, **kwargs):
            pass

        async def run(self, *args, **kwargs):
            calls.append("dispatch")
            raise asyncio.CancelledError()

    monkeypatch.setattr(liteagent_conversation, "LiteAgent", CancelledAgent)

    async def scenario():
        session = LiteAgentConversation({}, tmp_path / "session")
        sid = session.session_id
        with pytest.raises(asyncio.CancelledError):
            await session.ask("first", working_dir=tmp_path, timeout=1)
        with pytest.raises(RuntimeError, match="failed"):
            await session.ask("second", working_dir=tmp_path, timeout=1)
        assert session.session_id == sid and calls == ["dispatch"]
        await session.close()
        saved = json.loads((tmp_path / "session" / "conversation.json").read_text())
        assert saved["closed"] and saved["failed"] and saved["sequence"] == 1
        assert saved["messages"] == []

    asyncio.run(scenario())
