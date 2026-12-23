# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated JiuwenSwarm environment, output overflow recovery, source preflight, and task entry contracts."""

import asyncio
import base64
import json
import os
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from corsi.adapters.target.harness import jiuwenswarm as entry
from corsi.adapters.worker.client import AgentClient
from corsi.harness.jiuwenswarm import materialize_smoke
from corsi.harness.jiuwenswarm import runner as jiuwen
from corsi.harness.jiuwenswarm.task_policy import ENVIRONMENT_RESPONSE_BYTES
from corsi.harness.liteagent import LiteAgent, materialize
from corsi.substrate.metering.external_usage import UsageStats
from corsi.substrate.process.supervision import ProcessRun
from corsi.substrate.sandbox import task_entry
from tests.support.liteagent_http import provider
from tests.unit_tests.harness.jiuwenswarm.broker_payload import llm, task_payload

_RUNTIME = """import asyncio
import json
import os
from urllib.request import Request, urlopen

async def run(question, llm_config, emit, **request):
    emit(dict(kind="run_start", question=question))
    body = dict(
        model=llm_config["model_name"],
        messages=[dict(role="user", content=question)],
    )
    with urlopen(Request(
        llm_config["base_url"] + "/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + llm_config["api_key"],
                 "Content-Type": "application/json"},
    )) as response:
        answer = json.load(response)["choices"][0]["message"]["content"]
    emit(dict(kind="assistant", content=answer))
    os.write(2, b"x" * (5 * 1024 * 1024))
    await asyncio.sleep(60)
"""


class NativeOperatorTests(unittest.TestCase):
    def test_optional_backend_requires_independent_source_and_interpreter(self):
        with self.assertRaises(ValueError):
            AgentClient.normalize_config(dict(backend="jiuwenswarm", worker_execution="process"), base_dir=Path.cwd())
        config = AgentClient.normalize_config(
            dict(
                backend="jiuwenswarm",
                source_dir="fixed-source",
                python_executable=sys.executable,
            ),
            base_dir=Path.cwd(),
        )
        self.assertTrue(Path(config["source_dir"]).is_absolute())
        self.assertEqual(config["python_executable"], os.path.abspath(sys.executable))


class AuditTests(unittest.IsolatedAsyncioTestCase):
    def source(self, root):
        source = materialize(root / "candidate")
        (source / "runtime/agent.py").write_text(_RUNTIME, encoding="utf-8")
        return source

    async def test_native_output_overflow_is_failed_and_recovers_audit(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = self.source(root)
            with provider() as (llm_cfg, requests):
                result = await LiteAgent({"source_dir": str(source), "timeout": 10, "llm": llm_cfg}).run("audit")
            self.assertEqual(len(requests), 1)
            self.assertEqual(result.status, "error")
            self.assertIn("AgentOutputLimitExceeded", result.error_message)
            self.assertEqual(result.usage["model_calls"][0]["usage"]["total_tokens"], 6)
            self.assertTrue(result.usage["audit_recovered"])
            self.assertTrue(any(event["kind"] == "assistant" for event in result.trace_events))
            self.assertTrue(result.usage["interrupted"])


class SourcePreflightTests(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, cancel):
        observed = []
        started = asyncio.Event()

        class SlowGit(ProcessRun):
            async def execute(self, command, payload, **options):
                observed.append(self)
                started.set()
                return await super().execute([sys.executable, "-c", "import time; time.sleep(60)"], payload, **options)

        with TemporaryDirectory() as temporary, patch.object(jiuwen, "ProcessRun", SlowGit):
            task = asyncio.create_task(jiuwen.verify_source(Path(temporary), "pin", [], timeout=5 if cancel else 0.2))
            await asyncio.wait_for(started.wait(), 3)
            # This heartbeat must run while the Git stand-in is still waiting.
            await asyncio.sleep(0.05)
            self.assertFalse(task.done())
            if cancel:
                task.cancel()
            with self.assertRaises(asyncio.CancelledError if cancel else TimeoutError):
                await asyncio.wait_for(task, 10)
            self.assertEqual(len(observed), 1)
            self.assertTrue(observed[0].state["scope_closed"])
            self.assertTrue(observed[0].state["process_exited"])
            self.assertIsNone(observed[0].cleanup_error)

    async def test_source_cancellation_reaps_process(self):
        await self.exercise(True)


@pytest.fixture
def candidate(tmp_path):
    root = tmp_path / "candidate"
    materialize_smoke(root)
    return root


def test_container_entry_projects_only_native_model_fields_and_fixed_environment(
    candidate, tmp_path, monkeypatch, capsys
):
    observed = {}
    deadline = time.time() + 30
    metadata = dict(
        ready=True,
        source_dir="/fixed/sources/jiuwenswarm",
        python_executable="/fixed/venv/bin/python",
    )

    def environment(value):
        observed["deadline"] = value
        return metadata

    class Adapter:
        def __init__(self, config, **options):
            observed.update(config=config, options=options)

        def run_task(self, source, question, working, ctx):
            observed.update(
                question=question,
                ctx=ctx,
                source=(source / "prompts/system.md").read_bytes(),
                working=working,
                source_dir=source,
            )
            return "42", [], UsageStats(), None

    monkeypatch.setattr(entry, "checked_environment", environment)
    prepare = task_entry.prepare_task
    monkeypatch.setattr(
        task_entry,
        "prepare_task",
        lambda payload, **kwargs: prepare(
            payload,
            **kwargs,
            task_root=tmp_path / "work",
            temporary_root=tmp_path,
        ),
    )
    monkeypatch.setattr(jiuwen, "JiuwenSwarmAdapter", Adapter)
    task = dict(
        task_payload(),
        files={
            path.relative_to(candidate).as_posix(): base64.b64encode(path.read_bytes()).decode()
            for path in candidate.rglob("*")
            if path.is_file()
        },
        question="Public context",
        config=dict(
            llm(),
            api_key="task-local-placeholder",
            base_url="http://model-egress:8080/v1",
            reasoning_effort="high",
        ),
        deadline=deadline,
        timeout=30,
        enable_file_tools=False,
    )
    request = tmp_path / "request.json"
    request.write_text(json.dumps(task))
    monkeypatch.setenv("CORSI_TASK_REQUEST", str(request))
    entry.main()
    result = json.loads(capsys.readouterr().out)
    assert not request.exists() and not observed["source_dir"].exists()
    assert observed["working"] == tmp_path / "work"
    assert observed["question"] == "Public context"
    assert observed["source"] == (candidate / "prompts/system.md").read_bytes()
    assert result["output"] == "42" and result["error"] is None
    assert set(observed["config"]) == {"api_key", "base_url", "model_name", "max_tokens"}
    assert observed["options"]["source_dir"] == metadata["source_dir"] and observed["options"]["allowed_tools"] == ()
    assert observed["options"]["python_executable"] == metadata["python_executable"]
    assert observed["ctx"]["deadline"] == observed["deadline"] == deadline


def test_task_environment_uses_the_image_path_and_policy(tmp_path, monkeypatch):
    environment = tmp_path / "configured-backend"
    metadata = dict(ready=True, source_dir="verified-source", python_executable="verified-python")
    monkeypatch.setenv("CORSI_JIUWEN_BACKEND", str(environment))
    monkeypatch.setattr(entry, "time", lambda: 0)

    class Process:
        cleanup_error = None
        process = SimpleNamespace(returncode=0)

        async def execute(self, command, _payload, **settings):
            assert command[-1] == str(environment)
            assert settings["cwd"] == environment.parent
            assert settings["timeout"] == 25
            assert settings["output_limit"] == ENVIRONMENT_RESPONSE_BYTES
            return json.dumps(metadata).encode(), b""

    monkeypatch.setattr(entry, "ProcessRun", Process)
    assert entry.checked_environment(25) == metadata
    monkeypatch.setenv("CORSI_JIUWEN_BACKEND", "relative")
    with pytest.raises(ValueError, match="absolute image path"):
        entry.checked_environment(25)
