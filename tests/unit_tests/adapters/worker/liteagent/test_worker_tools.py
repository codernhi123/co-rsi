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


def test_broker_worker_returns_actual_scoped_edit(tmp_path, monkeypatch):
    import base64
    import json
    import struct

    from corsi.adapters.shared import broker_task, task_entry
    from corsi.adapters.worker.client import AgentClient
    from corsi.adapters.worker.liteagent import worker as liteagent
    from corsi.substrate.sandbox.gateways.local import run_chat_task
    from corsi.substrate.sandbox.payload import decode_files

    class Broker:
        def execute(self, request, *, cancelled):
            assert request["result_paths"] == ["workspace"]
            payload = json.loads(decode_files(request["files"])["corsi-task-request.json"])
            receipts = []

            def run_locally(execute):
                with task_entry.prepare_task(payload, export_root=tmp_path) as task:
                    options, question, source, workspace, _, _ = task
                    assert {path.name for path in workspace.iterdir()} == {
                        "editable.txt",
                        "readonly.txt",
                    }
                    receipts.append(execute(options, question, source, workspace, lambda _: None))
                    assert (workspace / "readonly.txt").read_bytes() == b"fixed"

            # Let the generated command resolve and invoke the Worker entry.
            # The local Broker supplies task staging and receipt I/O.
            prefix = broker_task.TASK_BOOTSTRAP + "Path('/tmp/task/workspace').mkdir(exist_ok=True)\n"
            command = request["argv"][-1]
            assert command.startswith(prefix)
            current = "from corsi.adapters.worker.liteagent import run_task_entry as main"
            assert current in command
            with monkeypatch.context() as local_task:
                local_task.setattr(task_entry, "run_event_task", run_locally)
                exec(command.removeprefix(prefix), {})
            (receipt,) = receipts
            exported = {
                f"workspace/{item.name}": base64.b64encode(item.read_bytes()).decode()
                for item in (tmp_path / "workspace").iterdir()
            }
            message = json.dumps(receipt).encode()
            return dict(
                **{key: request[key] for key in ("run_id", "task_id", "execution_id")},
                image_id="fixture",
                resources={"task": "fixture"},
                cleanup_confirmed=True,
                result=dict(
                    exit_code=0,
                    timed_out=False,
                    files=exported,
                    logs=base64.b64encode(struct.pack(">BxxxI", 1, len(message)) + message).decode(),
                    audit={"corsi-gateway-audit.json": base64.b64encode(b'{"records":[],"violations":[]}').decode()},
                ),
            )

    def attempt_readonly_edit(response):
        message = response["choices"][0]["message"]
        if "tool_calls" in message:
            message["tool_calls"].insert(
                0,
                {
                    "id": "denied-edit",
                    "type": "function",
                    "function": {
                        "name": "write_file",
                        "arguments": json.dumps({"path": "readonly.txt", "content": "deny-me"}),
                    },
                },
            )

    with provider(editing=True, transform=attempt_readonly_edit) as (llm, requests):

        async def via_local_model(execute, source, prompt, workspace, config, *, broker_owned, **options):
            assert broker_owned
            return await run_chat_task(
                execute,
                source,
                prompt,
                workspace,
                dict(config, llm=llm),
                **options,
            )

        monkeypatch.setattr(liteagent, "run_chat_task", via_local_model)
        monkeypatch.setattr(broker_task, "client_from_environment", Broker)
        monkeypatch.setenv("MODEL_NAME", llm["model_name"])
        result = asyncio.run(
            AgentClient(container_image="fixture", max_turns=3).invoke(
                operation="edit",
                instruction="Update editable.txt.",
                files={"editable.txt": b"before", "readonly.txt": b"fixed"},
                editable=["editable.txt"],
                scope=dict(
                    editable_globs=["editable.txt"], readonly_globs=["readonly.txt"], no_access_globs=["hidden.txt"]
                ),
            )
        )
    assert result["error"] is None
    assert result["files"] == {"editable.txt": b"updated", "readonly.txt": b"fixed"}
    assert result["records"][0]["written_paths"] == ["editable.txt"]
    assert len(requests) == 2
    [denied] = [
        message["content"] for message in requests[-1]["messages"] if message.get("tool_call_id") == "denied-edit"
    ]
    assert "Task file access denied by scope" in denied


if __name__ == "__main__":
    unittest.main()
