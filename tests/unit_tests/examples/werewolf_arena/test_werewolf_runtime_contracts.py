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
    for backend in ("jiuwenswarm", "liteagent", "codex"):
        assert sum(agent["args"][agent["args"].index("--backend") + 1] == backend for agent in agents.values()) == 2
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


def test_jiuwen_native_config_stays_fixed_while_turn_deadlines_change(tmp_path, monkeypatch):
    from corsi.adapters.worker.jiuwenswarm.session import JiuwenSwarmSessionDriver

    calls = []

    async def run_turn(driver, turn, workspace, prompt_file, state):
        calls.append(turn)
        if len(calls) == 3:
            await asyncio.sleep(0.2)
        (state / "receipt.json").write_text(json.dumps(dict(usage={}, history_evidence={}, lifecycle=[])))
        return dict(native_session_id="one-native-session", answer='{"action":{"target":0},"memory":{}}')

    monkeypatch.setattr(JiuwenSwarmSessionDriver, "arun_turn", run_turn)

    async def scenario():
        session = Conversation(
            "jiuwenswarm", "player only", tmp_path / "session", dict(model_name="fixture", max_tokens=None)
        )
        await session.ask("first", 10)
        await session.ask("second", 5)
        assert [call["driver"]["timeout"] for call in calls] == [10, 10]
        assert calls[1]["previous_session_id"] == "one-native-session"
        native = session.native_directory
        assert native != session.directory
        assert native.exists()
        assert calls[0]["directory"] == str(native)
        with pytest.raises(TimeoutError):
            await session.ask("third", 0.01)
        assert session.failed
        with pytest.raises(RuntimeError, match="failed"):
            await session.ask("no reset", 10)
        assert len(calls) == 3
        await session.close()
        assert not native.exists()

    asyncio.run(scenario())
