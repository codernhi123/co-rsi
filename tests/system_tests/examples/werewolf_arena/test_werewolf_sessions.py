# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import asyncio
import json
from pathlib import Path

import pytest

from corsi.adapters.benchmark.games.werewolf.context.game.conversation import Conversation
from tests.support.liteagent_http import provider

pytestmark = pytest.mark.live_env


@pytest.mark.skipif(not Path("/opt/corsi-backends/jiuwenswarm").is_dir(), reason="Native Linux backend required")
def test_jiuwen_gameplay_native_session_persists_and_isolates(tmp_path, monkeypatch):
    with provider() as (model, requests):
        monkeypatch.setenv("OPENAI_API_KEY", model["api_key"])
        monkeypatch.setenv("OPENAI_BASE_URL", model["base_url"])
        monkeypatch.setenv("MODEL_NAME", model["model_name"])

        async def scenario():
            config = dict(model, max_tokens=None)
            one = Conversation(
                "jiuwenswarm", "You are PLAYER-ONE. No file access. Reply directly.", tmp_path / "one", config
            )
            two = Conversation(
                "jiuwenswarm", "You are PLAYER-TWO. No file access. Reply directly.", tmp_path / "two", config
            )
            try:
                _, a = await one.ask("SECRET-ONE", 90)
                _, b = await one.ask("CONTINUE-ONE", 90)
                _, c = await two.ask("SECRET-TWO", 90)
                assert a["session_id"] == b["session_id"] != c["session_id"]
                assert b["resumed"] and b["history_evidence"]["native_history_persisted"]
                assert b["history_evidence"]["message_count"] > b["history_evidence"]["prior_message_count"]
                bodies = [json.dumps(r.get("messages", [])) for r in requests]
                assert any("CONTINUE-ONE" in r and "SECRET-ONE" in r for r in bodies)
                assert all("SECRET-ONE" not in r for r in bodies if "SECRET-TWO" in r)
                assert all(not r.get("tools") for r in requests)
                assert all("Improve only the editable files" not in r for r in bodies)
            finally:
                await one.close()
                await two.close()
            assert (tmp_path / "one/closed.json").is_file()

        asyncio.run(scenario())


@pytest.mark.skipif(not Path("/opt/corsi-backends/jiuwenswarm").is_dir(), reason="Native Linux backend required")
def test_eight_jiuwen_players_continue_without_reset(tmp_path, monkeypatch):
    # Four concurrent six-player matches can have eight live Jiuwen seats.
    scopes = tmp_path / "child-scopes"
    scopes.mkdir()
    # Exercise the same durable admission/registration path used by managed
    # evaluations, not just standalone native subprocesses.
    monkeypatch.setenv("CORSI_EXECUTION_SCOPES", str(scopes))
    with provider() as (model, requests):
        monkeypatch.setenv("OPENAI_API_KEY", model["api_key"])
        monkeypatch.setenv("OPENAI_BASE_URL", model["base_url"])

        async def player(index):
            session = Conversation(
                "jiuwenswarm", f"PLAYER-{index}. Reply directly.", tmp_path / str(index), dict(model, max_tokens=None)
            )
            try:
                _, first = await session.ask(f"PRIVATE-{index}", 120)
                _, second = await session.ask(f"CONTINUE-{index}", 120)
                assert first["session_id"] == second["session_id"]
                assert second["history_evidence"]["message_count"] > first["history_evidence"]["message_count"]
                assert not session.failed
                return second["session_id"]
            finally:
                await session.close()

        async def scenario():
            identities = await asyncio.gather(*(player(i) for i in range(8)))
            assert len(set(identities)) == 8

        asyncio.run(scenario())
        bodies = [json.dumps(r.get("messages", [])) for r in requests]
        for i in range(8):
            assert any(f"CONTINUE-{i}" in body and f"PRIVATE-{i}" in body for body in bodies)
            other_markers = [f"PRIVATE-{j}" for j in range(8) if j != i]
            for body in bodies:
                if f"PRIVATE-{i}" in body:
                    assert all(marker not in body for marker in other_markers)
        assert all(not r.get("tools") for r in requests)
        records = [json.loads(p.read_text()) for p in scopes.iterdir() if p.name.isdigit()]
        assert records and all(row.get("confirmed_empty") for row in records)
        assert not list(scopes.glob("pending-*"))


@pytest.mark.skipif(not Path("/.dockerenv").is_file(), reason="Isolated native tool fixture required")
def test_codex_optimizer_edits_in_a_separate_native_run(tmp_path, monkeypatch):
    from corsi.adapters.worker.native_edit import call_backend
    from tests.support.codex_provider import events
    from tests.support.codex_provider import provider as responses

    workspace = tmp_path / "optimizer-workspace"
    workspace.mkdir()
    (workspace / "harness.json").write_text('{"changed":false}')
    edit_response = events(
        call=("exec_command", dict(cmd="printf '%s' '{\"changed\":true}' > harness.json", max_output_tokens=1000))
    )
    with responses([edit_response, events('{"done":true}')]) as (url, requests):
        monkeypatch.setenv("OPENAI_API_KEY", "fixture")
        monkeypatch.setenv("OPENAI_BASE_URL", url)
        monkeypatch.setenv("MODEL_NAME", "gpt-5.2")
        answer, audit = asyncio.run(
            call_backend(
                "codex",
                "Edit only harness.json in the current workspace; deliver complete intermediate files.",
                workspace,
                tmp_path / "optimizer-resources",
                ["harness.json"],
                60,
            )
        )
        assert audit["error"] is None, audit
        assert json.loads((workspace / "harness.json").read_text()) == dict(changed=True), requests[-1][1].get("input")
        assert len(requests) == 2
        assert all("PRIVATE-NATIVE-ID" not in json.dumps(body) for path, body in requests)
