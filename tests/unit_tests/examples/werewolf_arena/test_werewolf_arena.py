# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Werewolf arena scheduling, player isolation and cleanup."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from corsi.adapters.benchmark.games.werewolf.context.game.game import LANES, ROLES, Game
from corsi.adapters.benchmark.games.werewolf.context.game.harness import digest
from corsi.adapters.benchmark.games.werewolf.context.game.players import Player
from examples.werewolf_arena.src.arena import play, schedule
from examples.werewolf_arena.src.seed import baseline


class ArenaTests(unittest.TestCase):
    def test_parallel_game_failure_waits_for_other_decision_cleanup(self):
        from corsi.kernel.evaluation.evaluator import ExecutionUncertain

        async def run():
            active, cleaned = [], []
            both_started = asyncio.Event()

            async def decide(player, obs, timeout):
                active.append(obs["seat"])
                if len(active) == 1:
                    await both_started.wait()
                    raise ExecutionUncertain("test owned failure")
                both_started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cleaned.append(obs["seat"])

            from corsi.adapters.benchmark.games.werewolf.context.game.arena import Player as ArenaPlayer

            with tempfile.TemporaryDirectory() as tmp, patch.object(ArenaPlayer, "decide", decide):
                with self.assertRaises(ExecutionUncertain):
                    await play(schedule(3, 6)[0], work=Path(tmp), mode="native")
                self.assertEqual(len(active), 2)
                self.assertEqual(len(cleaned), 1)
                self.assertFalse((Path(tmp) / "replay.json").exists())

        asyncio.run(asyncio.wait_for(run(), timeout=5))

    def test_reused_native_training_game_replays_and_does_not_reuse_scores(self):
        from corsi.adapters.benchmark.games.werewolf.context.game.harness import publish
        from corsi.adapters.benchmark.games.werewolf.context.game.players import preview_action
        from examples.werewolf_arena.src.optimize import reuse_training_history

        products = {lane["id"]: baseline(lane) for lane in LANES}
        game = Game(42, roles=ROLES)
        while game.winner is None:
            seat = game.actor
            game.submit(
                seat,
                preview_action(game.observation(seat), game.lineup[seat]["direction"]),
                evidence={"backend": game.lineup[seat]["backend"], "error": None},
            )
        record = dict(game.record(), mode="native", products={k: digest(v) for k, v in products.items()})
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            publish(root / "replay.json", record)
            self.assertEqual(len(reuse_training_history(root / "replay.json", root / "history", products)), 1)
            import gzip

            compressed = root / "compressed/replay.json.gz"
            compressed.parent.mkdir()
            compressed.write_bytes(gzip.compress((root / "replay.json").read_bytes()))
            self.assertEqual(len(reuse_training_history(compressed.parent, root / "compressed-history", products)), 1)
            report = json.loads((root / "history/report.json").read_text())
            self.assertFalse(report["formal_scores_reused"])
            self.assertEqual(report["kind"], "reused_training_history")
            publish(root / "wrong.json", dict(record, winner="wolf" if record["winner"] != "wolf" else "village"))
            with self.assertRaisesRegex(ValueError, "does not reproduce"):
                reuse_training_history(root / "wrong.json", root / "rejected", products)
            publish(root / "preview.json", dict(record, mode="preview"))
            with self.assertRaisesRegex(ValueError, "native players"):
                reuse_training_history(root / "preview.json", root / "rejected", products)

    def test_native_player_keeps_memory_in_its_own_seat(self):
        from corsi.adapters.benchmark.games.werewolf.context.game import players

        async def run(work):
            game = Game(7, roles=ROLES)
            game.phase, game.queue = "speech", [4]
            observation = game.observation(4)
            player = Player(LANES[0], baseline(LANES[0]), mode="native", work=work / "a")
            other = Player(LANES[4], baseline(LANES[4]), mode="native", work=work / "b")
            answer = {"action": {"speech": "hello"}, "memory": {"own": 4}}
            player.conversation = AsyncMock()
            player.conversation.ask.return_value = (json.dumps(answer), {"error": None})
            with patch.object(players, "transform", side_effect=[{"observation": observation}, answer]):
                action, _, fault = await player.decide(observation, 10)
            self.assertIsNone(fault)
            self.assertEqual(action, answer["action"])
            self.assertEqual(player.memory, {"own": 4})
            self.assertEqual(other.memory, {})

        with tempfile.TemporaryDirectory() as tmp:
            asyncio.run(run(Path(tmp)))

    def test_uncertain_native_cleanup_stops_instead_of_falling_back(self):
        from corsi.adapters.benchmark.games.werewolf.context.game import players
        from corsi.kernel.evaluation.evaluator import ExecutionUncertain

        with tempfile.TemporaryDirectory() as tmp:
            player = Player(LANES[0], baseline(LANES[0]), mode="native", work=Path(tmp))
            player.conversation = AsyncMock()
            player.conversation.ask.side_effect = ExecutionUncertain("Owned process cleanup unconfirmed")
            observation = Game(7, roles=ROLES).observation(0)
            with patch.object(players, "transform", return_value={"observation": observation}):
                with self.assertRaises(ExecutionUncertain):
                    asyncio.run(player.decide(observation, 10))


if __name__ == "__main__":
    unittest.main()
