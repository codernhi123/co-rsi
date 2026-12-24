# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise the shipped runtime and real child processes against local HTTP only."""

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from corsi.adapters.shared.backends import create_worker
from corsi.adapters.worker.workspace.staging import ScopeSpec
from corsi.harness.liteagent import LiteAgent
from tests.support.liteagent_http import provider


class BuiltinTests(unittest.TestCase):
    def test_ask_has_no_file_editor_and_uses_public_observer(self):
        with provider() as (llm, requests):
            results = []
            agent = LiteAgent({"llm": llm, "timeout": 30}, on_result=lambda prompt, result: results.append(result))
            self.assertEqual(asyncio.run(agent.ask("Analyze only.")), "42")
            names = [tool["function"]["name"] for tool in requests[0].get("tools", [])]
            self.assertNotIn("write_file", names)
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0].usage["model_calls"][0]["usage"]["total_tokens"], 6)

    def test_worker_executes_real_file_tool_and_audits_writeback(self):
        with provider(editing=True) as (llm, requests), TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "editable.txt").write_text("before", encoding="utf-8")
            worker = create_worker(llm, timeout=30)
            self.assertEqual(
                worker.edit(root, "Update editable.txt.", ScopeSpec(["editable.txt"], [], [])),
                ["editable.txt"],
            )
            self.assertEqual((root / "editable.txt").read_text(), "updated")
            record = worker.records[0]
            self.assertTrue(record["committed"])
            self.assertFalse(record["usage"].usage_unknown)
            self.assertEqual(record["usage"].total_tokens, 12)
            self.assertEqual(len(requests), 2)
            self.assertIn("CO-RSI Worker", requests[0]["messages"][0]["content"])
