# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline contract checks: invalid input must not launch a model request."""

import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from corsi.harness.liteagent.runner import LiteAgentAdapter


class AdapterInputTests(unittest.TestCase):
    def test_missing_candidate_returns_structured_error(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            output, steps, usage, error = asyncio.run(LiteAgentAdapter({}).arun_task(root / "missing", "test", root))
            self.assertEqual((output, steps, usage.llm_calls), ("", [], 0))
            self.assertIn("FileNotFoundError", error)

    def test_task_workspace_cannot_overlap_candidate(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            output, steps, usage, error = asyncio.run(LiteAgentAdapter({}).arun_task(root, "test", root))
            self.assertEqual((output, steps, usage.llm_calls), ("", [], 0))
            self.assertIn("separate trees", error)


class BuiltinBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_runner_hands_the_expanded_candidate_to_the_executor(self):
        from unittest.mock import patch

        from corsi.harness.liteagent import AgentResult, materialize

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            candidate = materialize(root / "candidate")
            working = root / "task"
            working.mkdir()
            observed = {}

            async def execute(source, prompt, workspace, config, **options):
                observed.update(source=source, working=workspace, timeout=config["timeout"])
                return AgentResult(
                    output="42",
                    usage={
                        "model_calls": [
                            {
                                "usage": {
                                    "prompt_tokens": 1000,
                                    "completion_tokens": 2000,
                                    "total_tokens": 3000,
                                }
                            }
                        ]
                    },
                    audit={
                        "records": [
                            {
                                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
                            }
                        ]
                    },
                )

            with patch("corsi.harness.liteagent.runtime.process.execute_candidate", execute):
                output, steps, usage, error = await LiteAgentAdapter({}, timeout=9).arun_task(candidate, "q", working)
            self.assertEqual((output, error, usage.total_tokens, usage.llm_calls), ("42", None, 5, 1))
            self.assertEqual(observed, dict(source=candidate.resolve(), working=working.resolve(), timeout=9))
            self.assertTrue(any(step["type"] == "trusted_model_gateway" for step in steps))
