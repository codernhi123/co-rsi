# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import unittest

from corsi.adapters.benchmark.games.werewolf.context.game.game import LANES, ROLES, Game


def test_guard_blocks_wolf_attack_and_cannot_repeat_or_leak():
    game = Game(1, roles=ROLES)
    game.submit(0, dict(target=4))
    game.submit(1, dict(target=4))
    game.submit(2, dict(target=0))
    assert game.phase == "night_guard"
    assert 3 in game.observation(3)["legal_targets"]  # Self-protection is legal.
    game.submit(3, dict(target=4))
    assert 4 in game.alive
    assert game.phase == "speech"
    assert all(e.get("action") != dict(target=4) for e in game.observation(5)["events"])
    game.phase, game.queue = "night_guard", [3]
    assert 4 not in game.observation(3)["legal_targets"]


class GameTests(unittest.TestCase):
    def game(self):
        from corsi.adapters.benchmark.games.werewolf.context.game.game import LEGACY_ROLES

        lanes = [
            dict(id=f"{b}-{d}", backend=b, direction=d, name=d)
            for b in ("jiuwenswarm", "liteagent")
            for d in ("evidence", "modeling", "planning", "persuasion")
        ]
        return Game(7, roles=LEGACY_ROLES, lineup=lanes)

    def night(self, game, victim=4, check=0, potion=None):
        game.submit(0, {"target": victim})
        game.submit(1, {"target": victim})
        game.submit(2, {"target": check})
        game.submit(3, potion or {"potion": "pass"})

    def test_secrets_do_not_cross_player_observations_or_public_state(self):
        game = self.game()
        self.assertEqual(game.observation(0)["teammates"], [1])
        self.assertNotIn("teammates", game.observation(4))
        self.assertTrue(all(p["role"] is None for p in game.view()["players"]))
        self.assertIsNone(game.view()["actor"])
        game.submit(0, {"target": 4})
        self.assertFalse(any(e.get("seat") == 0 for e in game.visible_events(4)))
        game.submit(1, {"target": 4})
        game.submit(2, {"target": 1})
        game.submit(3, {"potion": "save"})
        self.assertIn(4, game.alive)
        self.assertEqual(len([e for e in game.observation(2)["events"] if e["kind"] == "check"]), 1)
        self.assertFalse(any(e["kind"] == "check" for e in game.observation(4)["events"]))
        self.assertTrue(all(p["role"] is None for p in game.view(reveal=True)["players"]))

    def test_witch_cannot_self_save_and_dying_seer_gets_no_result(self):
        game = self.game()
        self.night(game, victim=3, potion={"potion": "save"})
        self.assertNotIn(3, game.alive)
        self.assertTrue(game.potions["save"])
        self.assertTrue(any(e["kind"] == "fault" for e in game.events))
        game = self.game()
        self.night(game, victim=2)
        self.assertFalse(any(e["kind"] == "check" for e in game.events))
        with self.assertRaises(ValueError):
            game.submit(2, {"speech": "死人发言"})

    def test_simultaneous_ballots_and_one_runoff(self):
        game = self.game()
        self.night(game)
        while game.phase == "speech":
            game.submit(game.actor, {"speech": "先听大家的依据。"})
        voters = list(game.queue)
        # Seven votes: 3 each for seats 0/1, one for seat 2.
        choices = {0: 1, 1: 0, 2: 0, 3: 0, 5: 1, 6: 1, 7: 2}
        self.assertCountEqual(voters, choices)
        for index, seat in enumerate(voters):
            target = choices.get(seat)
            self.assertIsNotNone(target)
            if index == len(voters) - 1:
                self.assertFalse(any(e["kind"] == "votes" for e in game.visible_events()))
            game.submit(seat, {"target": target})
        self.assertEqual(game.runoff, [0, 1])
        self.assertEqual(sum(e["kind"] == "votes" for e in game.events), 1)
        for seat in list(game.queue):
            game.submit(seat, {"target": 1 if seat == 0 else 0})
        self.assertNotIn(0, game.alive)
        self.assertEqual(game.day, 2)

    def test_no_bool_or_out_of_range_action(self):
        game = self.game()
        game.submit(0, {"target": True})
        self.assertTrue(any(e["kind"] == "fault" for e in game.events))
        self.assertEqual(game.pending[0], 2)
        with self.assertRaises(ValueError):
            game.view(-1)


def test_local_probe_exposes_records_without_native_session_storage(monkeypatch, capsys, tmp_path):
    import json
    import runpy
    import shutil
    import sys
    from pathlib import Path
    from types import SimpleNamespace

    from examples.werewolf_arena.src.managed import CONTEXT, SEED

    shutil.copytree(SEED / "agents", tmp_path / "agents")
    shutil.copytree(CONTEXT, tmp_path / "context")
    created = []

    async def fake_match(request):
        output = Path(request["output"])
        created.append(output)
        (output / "private-session.json").write_text('{"session_id":"PRIVATE-NATIVE-ID"}')
        replay = dict(
            seed=1,
            roles=list(ROLES),
            lineup=LANES,
            winner="wolf",
            reason="fixture",
            events=[
                dict(
                    kind="decision", visibility=0, action=dict(target=4), evidence=dict(session_id="PRIVATE-NATIVE-ID")
                )
            ],
        )
        path = output / "replay.json"
        path.write_text(json.dumps(replay))
        return dict(replay=str(path), winner="wolf", development_metrics={LANES[0]["id"] + ".development_score": 1})

    monkeypatch.setitem(sys.modules, "context.tools.match", SimpleNamespace(match=fake_match))
    monkeypatch.setenv("CORSI_ACTIVE_AGENT", LANES[0]["id"])
    monkeypatch.chdir(tmp_path)
    runpy.run_path(str(tmp_path / "context/tools/probe.py"), run_name="__main__")
    output = capsys.readouterr().out
    result = json.loads(output)
    assert result["training_record"]["events"][0]["action"] == dict(target=4)
    assert "PRIVATE-NATIVE-ID" not in output and "replay" not in result
    assert all(not path.exists() for path in created)
