# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Training projections, answer parsing, schedules, scores and scenario configuration."""

import json
import unittest
from collections import Counter
from unittest.mock import patch

from corsi.adapters.benchmark.games.werewolf.context.game.game import LANES, ROLES
from corsi.adapters.benchmark.games.werewolf.context.game.harness import parse_answer
from examples.werewolf_arena.src.arena import paired, schedule
from examples.werewolf_arena.src.server import checked_config


class ArenaContractTests(unittest.TestCase):
    def test_training_projection_preserves_every_action_without_transport_audits(self):
        from examples.werewolf_arena.src.optimize import training_record

        event = {"kind": "decision", "seat": 2, "action": {"target": 1}, "evidence": {"usage": {"tokens": 999}}}
        original = dict(
            seed=7,
            roles=ROLES,
            lineup=LANES,
            winner="village",
            reason="wolves_eliminated",
            events=[event],
            view={"events": [event]},
        )
        projected = training_record(original)
        self.assertEqual(projected["events"], [{"kind": "decision", "seat": 2, "action": {"target": 1}}])
        self.assertEqual(projected["roles"], ROLES)
        self.assertNotIn("view", projected)
        self.assertIn("evidence", original["events"][0])

    def test_invalid_optional_memory_keeps_only_a_strictly_decoded_action(self):
        repairs = []
        result = parse_answer(
            '{"action":{"speech":"投票理由已经明确。","memory":{"reads":{"a":"b"}],"x":1}}', on_repair=repairs.append
        )
        self.assertEqual(result, {"action": {"speech": "投票理由已经明确。"}})
        self.assertEqual(repairs, ["discarded_invalid_memory"])
        result = parse_answer('{"action":{"potion":"poison","target":2},"memory":{"reads":broken}}')
        self.assertEqual(result["action"], {"potion": "poison", "target": 2})
        for invalid in (
            '{"action":{"target":unknown},"memory":{}}',
            '{"action":{"speech":"未结束,"memory":{}}',
            '{"action":{"target":1',
            '{"action":{"target":5},"memory":',
        ):
            with self.assertRaises(json.JSONDecodeError):
                parse_answer(invalid)

    def test_schedule_role_and_seat_balance(self):
        plans = schedule(42, 24)
        for lane in LANES:
            seats, roles = [], []
            for p in plans:
                seat = next(i for i, entry in enumerate(p["lineup"]) if entry["id"] == lane["id"])
                seats.append(seat)
                roles.append(p["roles"][seat])
            self.assertEqual(Counter(seats), Counter({s: 4 for s in range(6)}))
            self.assertEqual(Counter(roles), Counter(wolf=8, guard=4, seer=4, villager=8))
        self.assertEqual(plans, schedule(42, 24))
        with self.assertRaises(ValueError):
            schedule(42, 7)

    def test_paired_promotion_uses_balanced_roles_not_raw_wins(self):
        parent = {
            "complete": True,
            "counts": {"wolf": 2, "village": 6},
            "balanced_win_rate": 0.5,
            "teams": ["wolf"] * 2 + ["village"] * 6,
            "outcomes": [1, 0, 1, 1, 1, 0, 0, 0],
        }
        # One extra wolf win outweighs losing one village win under equal team weights.
        candidate = dict(parent, balanced_win_rate=2 / 3, outcomes=[1, 1, 1, 1, 0, 0, 0, 0])
        result = paired(parent, candidate)
        self.assertTrue(result["promoted"])
        self.assertAlmostEqual(result["delta"], 1 / 6)
        self.assertEqual((result["paired_wins"], result["paired_losses"]), (1, 1))
        self.assertFalse(paired(parent, dict(candidate, complete=False))["promoted"])

    def test_real_config_validation(self):
        for body in ({"games": True}, {"rounds": 0}, {"evaluation_games": 9}, {"api_key": "x"}):
            with self.assertRaises(ValueError):
                checked_config(body)
        self.assertEqual(checked_config({})["evaluation_games"], 6)

    def test_reasoning_models_receive_sufficient_configurable_output_budget(self):
        from corsi.adapters.benchmark.games.werewolf.context.game.players import model_config, output_limit

        with patch.dict(
            "os.environ",
            {"OPENAI_API_KEY": "fixture", "OPENAI_BASE_URL": "http://fixture", "MODEL_NAME": "reasoning-fixture"},
            clear=True,
        ):
            self.assertIsNone(model_config()["max_tokens"])
            self.assertIsNone(output_limit("OPTIMIZER"))
            with patch.dict("os.environ", {"CORSI_WEREWOLF_PLAYER_MAX_TOKENS": "8192"}):
                self.assertEqual(model_config()["max_tokens"], 8192)
            for bad in ("0", "-1", "invalid"):
                with patch.dict("os.environ", {"CORSI_WEREWOLF_PLAYER_MAX_TOKENS": bad}):
                    with self.assertRaises(ValueError):
                        model_config()
