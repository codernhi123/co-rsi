# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest

from corsi.harness.liteagent import LiteAgent, materialize
from tests.support.paths import PROJECT
from tests.support.replay import replay_server

pytestmark = pytest.mark.replay_e2e


class BuiltinTests(unittest.TestCase):
    def test_isolated_native_runtime_executes_shell_tool(self):
        with replay_server(PROJECT / "tests/cassettes/agents/liteagent_shell_roundtrip.jsonl", mode="replay") as srv:
            result = asyncio.run(LiteAgent({"llm": srv.llm_config(), "timeout": 30}).run("Use the shell."))
        self.assertEqual(result.status, "finished", result.error_message)
        self.assertEqual(len(srv.requests), 2)
        tool_result = next(
            message["content"]
            for message in srv.requests[1]["body"]["messages"]
            if message["role"] == "tool"
        )
        self.assertIn("NATIVE_SHELL_OK", tool_result)
        self.assertEqual(json.loads(tool_result)["exit_code"], 0)

    def test_call_resources_are_isolated(self):
        with TemporaryDirectory() as temporary:
            source = materialize(Path(temporary) / "source")
            original = (source / "prompts/system.md").read_text()
            (source / "runtime/agent.py").write_text(
                """from pathlib import Path
async def run(**request):
    marker = Path(request["workspace_dir"]) / "prompts/system.md"
    original = marker.read_text()
    marker.write_text("modified only in run")
    return {"stop_reason": "completed", "answer": original, "usage": [], "messages": [], "turns": 0}
""",
                encoding="utf-8",
            )
            agent = LiteAgent({"source_dir": str(source)})
            result = asyncio.run(agent.run("q"))
            self.assertEqual(result.output, original)
            self.assertEqual((source / "prompts/system.md").read_text(), original)

    def test_timeout_and_cancellation_clean_up_process(self):
        from corsi.substrate.process.supervision import ProcessRun

        instances = []

        class ObservedProcess(ProcessRun):
            def __init__(self):
                super().__init__()
                instances.append(self)

        with TemporaryDirectory() as temporary:
            source = materialize(Path(temporary) / "source")
            (source / "runtime/agent.py").write_text(
                "import asyncio\nasync def run(**request):\n    await asyncio.sleep(60)\n",
                encoding="utf-8",
            )
            with patch("corsi.harness.liteagent.runtime.process.ProcessRun", ObservedProcess):
                result = asyncio.run(LiteAgent({"source_dir": str(source), "timeout": 0.3}).run("q"))
                self.assertEqual(result.status, "error")
                self.assertIn("TimeoutError", result.error_message)

                async def cancel():
                    task = asyncio.create_task(LiteAgent({"source_dir": str(source)}).run("q"))
                    while not instances or instances[-1].communication is None:
                        await asyncio.sleep(0.01)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task

                # Exclude the already completed timeout process from the readiness check.
                instances.clear()
                asyncio.run(cancel())
                self.assertTrue(instances[-1].state["process_exited"])
                self.assertTrue(instances[-1].state["scope_closed"])


if __name__ == "__main__":
    unittest.main()
