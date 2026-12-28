# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Budget validation, key redaction and interrupted native-run audit recovery."""

import asyncio
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest

from corsi.adapters.shared.backends import create_target
from corsi.harness.liteagent import LiteAgent, materialize
from corsi.harness.liteagent.resources.runtime.workspace import WorkspaceBundle
from corsi.harness.liteagent.resources.tools.files import attach

_RUNTIME = """import asyncio
from pathlib import Path
async def run(emit, **request):
    emit({'kind':'run_start','question':request['question']})
    emit({'kind':'model_usage','usage':{'prompt_tokens':3,'completion_tokens':2,'total_tokens':5}})
    emit({'kind':'model_turn','turn':1})
    emit({'kind':'assistant','content':'observed audit-key'})
    (Path(request['working_dir'])/'ready').write_text('ready')
    await asyncio.sleep(60)
"""


class ValidationTests(unittest.TestCase):
    def test_config_and_terminal_protocol_validation(self):
        from corsi.harness.liteagent.runtime.process import _terminal

        agent = LiteAgent()
        agent.config["max_turns"] = 0
        with patch("corsi.harness.liteagent.runtime.process.ProcessRun") as process:
            with self.assertRaises(ValueError):
                asyncio.run(agent.run("no request"))
            process.assert_not_called()

        terminal = {
            "stop_reason": "completed",
            "answer": "42",
            "messages": [],
            "turns": 1,
            "usage": [],
        }
        for field, value in (("messages", "invalid"), ("turns", True), ("stop_reason", None)):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "Invalid LiteAgent result protocol"):
                _terminal({**terminal, field: value})


@pytest.mark.parametrize(
    ("interactive", "rejected", "retried", "expected"),
    [
        pytest.param(True, None, None, "error", id="missing-digests"),
        pytest.param(True, "bad", "bad", "error", id="malformed-digests"),
        pytest.param(True, "a" * 64, "b" * 64, "error", id="different-routes"),
        pytest.param(True, "a" * 64, "a" * 64, "finished", id="same-route"),
        pytest.param(False, "a" * 64, "a" * 64, "error", id="non-interactive"),
    ],
)
def test_execute_candidate_metered_rate_limit(tmp_path, interactive, rejected, retried, expected):
    from corsi.harness.liteagent.runtime.process import execute_candidate
    from corsi.substrate.metering.external_usage import collect_usage, usage_is_complete

    source = materialize(tmp_path / "candidate")
    (source / "runtime/agent.py").write_text(
        "async def run(emit, **request):\n"
        "    emit({'kind': 'run_end'})\n"
        "    return dict(stop_reason='completed', answer='done', messages=[], turns=1)\n",
        encoding="utf-8",
    )
    working = tmp_path / "task"
    working.mkdir()

    # With both receipts present, the target skips its missing-usage recovery check.
    def record(endpoint, **fields):
        request = dict(messages_sha256="d" * 64, tool_count=1)
        if endpoint is not None:
            request["upstream_endpoint_sha256"] = endpoint
        usage = dict(prompt_tokens=1, completion_tokens=1, total_tokens=2)
        return dict(model="m", request_audit=request, usage=usage, **fields)

    async def settle():
        records = [
            record(rejected, status_code=429, error="Model HTTP 429", retryable_rate_limit=True),
            record(retried, status_code=200, finish_reason="stop"),
        ]
        return dict(records=records, violations=[]), None

    result = asyncio.run(
        execute_candidate(
            source,
            "audit",
            working,
            {"runtime_tools": {"browser": {}} if interactive else None},
            model_address="http://localhost",
            task_token="test-token",
            settle_model=settle,
        )
    )
    assert result.output == "done"
    assert usage_is_complete(collect_usage(result.usage["model_calls"]))
    assert result.status == expected
    if expected == "error":
        assert "Model HTTP 429" in result.error_message
    else:
        assert result.error_message is None


class AuditTests(unittest.IsolatedAsyncioTestCase):
    def source(self, root):
        source = materialize(root / "candidate")
        (source / "runtime/agent.py").write_text(_RUNTIME, encoding="utf-8")
        return source

    async def test_target_timeout_retains_trace_without_accepting_candidate_usage(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = self.source(root)
            working = root / "task"
            working.mkdir()
            output, steps, usage, error = await create_target({"api_key": "audit-key"}, timeout=5).arun_task(
                source, "audit", working
            )
            self.assertEqual((usage.llm_calls, usage.total_tokens), (0, 0))
            self.assertTrue(usage.usage_unknown)
            self.assertIn("TimeoutError", error)
            self.assertEqual(sum(step["type"] == "runtime_event" for step in steps), 3)
            self.assertNotIn("audit-key", json.dumps(steps))

    async def test_cancellation_preserves_audit_and_propagates_after_cleanup(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = self.source(root)
            working = root / "task"
            working.mkdir()
            observed = []
            agent = LiteAgent(
                {"source_dir": str(source), "timeout": 10},
                on_result=lambda prompt, result: observed.append(result),
            )
            task = asyncio.create_task(agent.run("audit", working))
            for _ in range(300):
                if (working / "ready").exists():
                    break
                await asyncio.sleep(0.01)
            self.assertTrue((working / "ready").exists())
            task.cancel()
            with self.assertRaises(asyncio.CancelledError) as caught:
                await task
            result = caught.exception.agent_result
            self.assertEqual(result.usage["model_calls"], [])
            self.assertTrue(result.usage["interrupted"])
            self.assertEqual(len(observed), 1)


class EditorScopeTests(unittest.IsolatedAsyncioTestCase):
    async def test_task_files_round_trip_and_byte_limit(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            bundle = WorkspaceBundle(root, "")
            attach(bundle, root)
            tools = {name: tool.call for name, tool in bundle.tools.items()}
            args = {"path": "notes/result.txt", "content": "演进结果"}
            await tools["write_file"](args, None)
            self.assertEqual(await tools["read_file"](args, None), args["content"])
            self.assertEqual(await tools["list_files"]({}, None), args["path"])
            with self.assertRaises(ValueError):
                await tools["write_file"]({**args, "content": "测" * 400000}, None)
            self.assertEqual((root / args["path"]).read_text(encoding="utf-8"), args["content"])
            await tools["delete_file"](args, None)
            self.assertFalse((root / args["path"]).exists())

    @unittest.skipUnless(os.name == "nt", "Windows path aliases")
    async def test_reserved_paths_rejected_for_read_write_delete_and_listing(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / ".git").mkdir()
            (root / ".git/config").write_text("original", encoding="utf-8")
            (root / "__PYCACHE__").mkdir()
            (root / "__PYCACHE__/cache.pyc").write_text("cache", encoding="utf-8")
            (root / "visible.txt").write_text("visible", encoding="utf-8")
            bundle = WorkspaceBundle(root, "")
            attach(bundle, root)
            tools = {name: tool.call for name, tool in bundle.tools.items()}
            for name in (
                ".GIT/config",
                ".GiT/config",
                ".git./config",
                ".git /config",
                ".git:stream",
                "__PYCACHE__/cache.pyc",
            ):
                for operation in ("read_file", "write_file", "delete_file"):
                    with (
                        self.subTest(path=name, operation=operation),
                        self.assertRaises(ValueError),
                    ):
                        await tools[operation]({"path": name, "content": "changed"}, None)
            self.assertEqual((root / ".git/config").read_text(), "original")
            self.assertEqual(await tools["list_files"]({}, None), "visible.txt")

    async def test_worker_tools_enforce_existing_file_allowlist_before_writing(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ("editable.txt", "readonly.txt"):
                (root / name).write_text("original", encoding="utf-8")
            bundle = WorkspaceBundle(root=root, system_prompt="")
            attach(bundle, root, editable_paths=["editable.txt"])
            self.assertNotIn("delete_file", bundle.tools)
            self.assertNotIn("delete_file", bundle.system_prompt)
            write = bundle.tools["write_file"].call
            for name in ("readonly.txt", "new.txt", "../outside.txt"):
                with self.subTest(path=name), self.assertRaises(ValueError):
                    await write({"path": name, "content": "bad"}, None)
            self.assertEqual((root / "readonly.txt").read_text(), "original")
            self.assertFalse((root / "new.txt").exists())
            await write({"path": "editable.txt", "content": "updated"}, None)
            self.assertEqual((root / "editable.txt").read_text(), "updated")
            (root / "editable.txt").unlink()
            with self.assertRaises(ValueError):
                await write({"path": "editable.txt", "content": "recreate"}, None)


if __name__ == "__main__":
    unittest.main()
