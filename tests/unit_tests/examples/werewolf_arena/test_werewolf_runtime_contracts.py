# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated Werewolf Arena managed recipe, delta context, and session deadline contracts."""

import asyncio
import json

import pytest

from corsi.adapters.benchmark.games.werewolf.context.game.conversation import Conversation
from examples.werewolf_arena.src.managed import SEED, recipe


def test_harness_task_declares_two_workers_per_framework_and_only_own_product():
    value = recipe(SEED)
    agents = value["orchestrator"]["operators"]["optimize"]["config"]["role_agents"]
    assert len(agents) == 6
    counts = {
        backend: sum(agent["args"][agent["args"].index("--backend") + 1] == backend for agent in agents.values())
        for backend in ("jiuwenswarm", "liteagent", "codex")
    }
    assert counts == {"jiuwenswarm": 2, "liteagent": 2, "codex": 2}
    entries = json.loads((SEED / "context/task.json").read_text())["agents"]
    for entry in entries:
        assert entry["editable"] == [f"agents/{entry['id']}/harness.json"]
        assert (SEED / entry["objective_file"]).is_file()
    assert value["orchestrator"]["use"] == "artifact_group"
    assert value["orchestrator"]["operators"]["gate"]["use"] == "group_lexicographic"


def test_native_player_sends_delta_in_the_actual_model_request(tmp_path, monkeypatch):
    from corsi.adapters.benchmark.games.werewolf.context.game import players
    from corsi.adapters.benchmark.games.werewolf.context.game.game import LANES, Game
    from corsi.adapters.benchmark.games.werewolf.context.game.players import Player
    from examples.werewolf_arena.src.seed import baseline
    from tests.support.liteagent_http import provider

    async def transform(product, method, payload, timeout):
        return payload if method == "prepare" else payload["answer"]

    monkeypatch.setattr(players, "transform", transform)

    def response(value):
        value["choices"][0]["message"]["content"] = json.dumps(dict(action=dict(target=0), memory=dict(suspect=0)))

    with provider(transform=response) as (config, requests):
        for key, name in [("api_key", "OPENAI_API_KEY"), ("base_url", "OPENAI_BASE_URL"), ("model_name", "MODEL_NAME")]:
            monkeypatch.setenv(name, config[key])

        async def scenario():
            lane = next(lane for lane in LANES if lane["backend"] == "liteagent")
            game = Game(1)
            game.phase = "vote"
            player = Player(lane, baseline(lane), mode="native", work=tmp_path)
            try:
                _, _, error = await player.decide(game.observation(2), 30)
                assert error is None
                game.emit("speech", seat=0, text="新增的公开证据")
                _, audit, error = await player.decide(game.observation(2), 30)
                assert error is None and audit["context_delivery"]["mode"] == "delta"
                assert audit["context_delivery"]["sent_events"] == 1
                assert audit["context_delivery"]["prompt_chars"] < audit["context_delivery"]["full_prompt_chars"]
            finally:
                await player.close()

        asyncio.run(scenario())
        assert len(requests) == 2
        messages = requests[1]["messages"]
        payload = json.loads(messages[-1]["content"].split("观察与内部工作记忆：\n", 1)[1])
        assert [event["text"] for event in payload["observation"]["events"]] == ["新增的公开证据"]
        assert "role" not in payload["observation"] and "players" not in payload["observation"]
        assert "memory" not in payload
        assert any("game_id" in row.get("content", "") for row in messages[:-1] if row["role"] == "user")


def test_acp_conversation_reuses_session_and_fails_closed_on_timeout(tmp_path, monkeypatch):
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[4]
    monkeypatch.setenv("PYTHONPATH", str(root))
    fake_server = (
        "import asyncio, json, sys\n"
        "from pathlib import Path\n"
        "from corsi.substrate.acp import ACPServer\n"
        "state = Path(sys.argv[1])\n"
        "class Backend:\n"
        "    async def new_session(self, cwd, mcp_servers):\n"
        "        state.write_text('0', encoding='utf-8')\n"
        "        return 'acp-player-1'\n"
        "    async def prompt(self, session_id, text, emit_update, request_permission):\n"
        "        n = int(state.read_text(encoding='utf-8')) + 1\n"
        "        state.write_text(str(n), encoding='utf-8')\n"
        "        if n == 3:\n"
        "            await asyncio.sleep(0.5)\n"
        "        await emit_update({'sessionUpdate': 'agent_message_chunk', "
        "'content': {'type': 'text', 'text': '{\"action\":{\"target\":0},\"memory\":{}}' }})\n"
        "        return {'stopReason': 'end_turn', 'usage': {'input_tokens': n, 'output_tokens': 1}}\n"
        "    async def cancel(self, session_id):\n"
        "        return None\n"
        "asyncio.run(ACPServer(Backend(), agent_capabilities={'loadSession': False}).serve())\n"
    )
    state_file = tmp_path / "turns.txt"
    cmd = [sys.executable, "-u", "-c", fake_server, str(state_file)]

    async def scenario():
        session = Conversation(
            "jiuwenswarm",
            "player only",
            tmp_path / "session",
            dict(model_name="fixture", max_tokens=None),
            adapter_command=cmd,
        )
        _, first = await session.ask("first", 10)
        _, second = await session.ask("second", 10)
        assert first["session_id"] == second["session_id"] == "acp-player-1"
        assert second["resumed"] is True
        native = session.native_directory
        assert native != session.directory
        assert native.exists()
        with pytest.raises(TimeoutError):
            await session.ask("third", 0.05)
        assert session.failed
        with pytest.raises(RuntimeError, match="failed"):
            await session.ask("no reset", 10)
        await session.close()
        assert not native.exists()

    asyncio.run(scenario())
