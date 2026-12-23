# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import base64
import json
from dataclasses import asdict

import pytest

from corsi.adapters.shared import broker_task as broker
from corsi.adapters.target.harness.dispatch import HarnessTaskRunner
from corsi.substrate.metering.external_usage import UsageStats
from corsi.substrate.sandbox.task_entry import materialize_request_files, read_request, write_result


@pytest.mark.parametrize("image", [None, "fixture-image"])
def test_dispatch_uses_selected_transport(tmp_path, monkeypatch, image):
    candidate = tmp_path / "candidate"
    working = tmp_path / "working"
    context = {"execution_id": "one", "deadline": 42}
    calls = []

    class Adapter(HarnessTaskRunner):
        container_image = image

        async def run_host(self, resources, prompt, workspace, ctx):
            calls.append(("host", resources, prompt, ctx))
            assert workspace == working
            return "host result"

    async def run_container(adapter, resources, prompt, ctx):
        assert adapter.container_image == image
        calls.append(("container", resources, prompt, ctx))
        return "container result"

    monkeypatch.setattr(broker, "run_task", run_container)
    chosen = "container" if image else "host"
    assert Adapter().run_task(candidate, "question", working, context) == f"{chosen} result"
    assert calls == [(chosen, candidate, "question", context)]


def test_task_entry_consumes_request_and_emits_result(tmp_path, monkeypatch, capsys):
    request_file = tmp_path / "request.json"
    request_file.write_text(
        json.dumps(
            {
                "question": "fixture",
                "files": {"nested/input.txt": base64.b64encode(b"candidate").decode()},
            }
        )
    )
    monkeypatch.setenv("CORSI_TASK_REQUEST", str(request_file))
    request = read_request()
    assert not request_file.exists()
    assert request["question"] == "fixture"
    destination = tmp_path / "snapshot"
    materialize_request_files(request, destination)
    assert (destination / "nested/input.txt").read_bytes() == b"candidate"
    usage = UsageStats(usage_unknown=True)
    steps = [{"type": "fixture"}]
    write_result("answer", steps, usage, None)
    assert json.loads(capsys.readouterr().out) == {
        "output": "answer",
        "steps": steps,
        "usage": asdict(usage),
        "error": None,
    }


def test_liteagent_target_events_and_answer_reach_broker_caller(tmp_path, monkeypatch):
    import asyncio
    import os
    import struct
    import subprocess
    import sys

    from corsi.harness.liteagent import RESOURCES
    from corsi.harness.liteagent.runner import LiteAgentAdapter
    from corsi.substrate.sandbox.payload import decode_files

    event = {"kind": "fixture"}
    child_runner = """
import sys
from functools import partial
from pathlib import Path
from corsi.adapters.shared import task_entry
from corsi.harness.liteagent.runner import LiteAgentAdapter
from corsi.substrate.metering.external_usage import UsageStats
from corsi.substrate.sandbox import task_entry as _sandbox_task_entry

def run_task(self, source, question, working):
    assert self.broker_owned and question == "fixture"
    assert (source / "agent.yaml").is_file()
    event = {"kind": "fixture"}
    self.on_event(event)
    return "final answer", [dict(type="runtime_event", agent_id="liteagent", record=e\
vent)], UsageStats(), None

LiteAgentAdapter.run_task = run_task
_sandbox_task_entry.prepare_task = partial(_sandbox_task_entry.prepare_task, task_root=Path(sys.argv[1]))

"""

    class Broker:
        def execute(self, request, *, cancelled):
            path = tmp_path / "task-request.json"
            path.write_bytes(decode_files(request["files"])["corsi-task-request.json"])
            child = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    child_runner
                    + request["argv"][-1]
                    .replace("/tmp/task/corsi-task-request.json", str(path))
                    .replace("/tmp/corsi-task-request.json", str(tmp_path / "private-request.json")),
                    str(tmp_path),
                ],
                env=dict(os.environ, CORSI_TASK_REQUEST=str(path)),
                capture_output=True,
                check=True,
            )
            assert not path.exists() and not (tmp_path / "private-request.json").exists()
            message = child.stdout
            frames = [json.loads(line) for line in message.splitlines()]
            assert frames[0] == {"corsi_task_event": event}
            assert frames[-1]["output"] == "final answer"
            return dict(
                run_id=request["run_id"],
                resources={"task": "fixture"},
                image_id="fixture",
                cleanup_confirmed=True,
                result=dict(
                    exit_code=0,
                    timed_out=False,
                    logs=base64.b64encode(struct.pack(">BxxxI", 1, len(message)) + message).decode(),
                    audit={"corsi-gateway-audit.json": base64.b64encode(b'{"records":[],"violations":[]}').decode()},
                ),
            )

    monkeypatch.setattr(broker, "client_from_environment", Broker)
    target = LiteAgentAdapter(
        dict(model_name="fixture", api_key="fixture", base_url="http://fixture", max_tokens=64),
        container_image="fixture",
    )
    output, steps, _, error = asyncio.run(target.arun_task(RESOURCES, "fixture", tmp_path))
    assert (output, error) == ("final answer", None)
    assert next(step for step in steps if step["type"] == "runtime_event")["record"] == event
