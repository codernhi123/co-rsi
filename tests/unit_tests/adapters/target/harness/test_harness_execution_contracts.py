# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated harness execution, junction safety, profile identity, and output-limit contracts."""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import yaml

from corsi.adapters.shared.backends import create_target
from corsi.adapters.target.harness.agent import AgentTarget
from corsi.adapters.worker.jiuwenswarm import JiuwenSwarmWorker
from corsi.adapters.worker.liteagent import LiteAgentWorker
from corsi.harness.harness_options import native_options, normalize_native
from corsi.harness.jiuwenswarm.runner import prompt_profile_identity
from corsi.harness.liteagent import RESOURCES, AgentResult
from corsi.kernel.evaluation.evaluator import Evaluator, Recovery, Task
from corsi.substrate.metering.external_usage import UsageStats
from corsi.substrate.storage.snapshot_store import FileRules, FileState, SnapshotStore, build_snapshot
from tests.support.evaluation import Benchmark
from tests.support.liteagent_http import provider


class AdapterRecoveryTests(unittest.TestCase):
    def test_public_adapter_keeps_answer_with_bad_usage_or_protocol(self):
        import corsi.harness.jiuwenswarm.runner as module

        for status in ("completed", "invalid-status", "cancelled", "overflow"):

            class FakeRun:
                cleanup_error = None

                def __init__(self):
                    self.process = SimpleNamespace(returncode=0)
                    self.stdout, self.stderr = b"", b""
                    self.stdout_truncated = False

                @property
                def state(self):
                    return {
                        "scope_assigned": True,
                        "scope_closed": True,
                        "process_exited": True,
                        "cleanup_error": None,
                    }

                async def execute(self, command, payload, *, status=status, **options):
                    request = json.loads(payload)
                    identity = {
                        "schema_version": "0.1",
                        "request_id": request["request_id"],
                        "session_id": "local-test",
                    }
                    rows = [
                        {
                            **identity,
                            "type": "event",
                            "sequence": 0,
                            "event_type": "chat.final",
                            "payload": {"content": "42"},
                        },
                        {
                            **identity,
                            "type": "event",
                            "sequence": 1,
                            "event_type": "chat.usage_metadata",
                            "payload": {
                                "metadata": {
                                    "usage_metadata": {
                                        "input_tokens": 5,
                                        "output_tokens": 2,
                                        "total_tokens": 7,
                                    }
                                }
                            },
                        },
                        {
                            **identity,
                            "type": "result",
                            "sequence": 2,
                            "status": status,
                            "exit_code": 0,
                            "usage": "malformed",
                        },
                    ]
                    self.stdout = "\n".join(map(json.dumps, rows)).encode()
                    if status == "cancelled":
                        raise asyncio.CancelledError()
                    if status == "overflow":
                        self.stdout_truncated = True
                    return self.stdout, b""

            with self.subTest(status=status), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                source = root / "engine"
                (source / "jiuwenswarm/resources").mkdir(parents=True)
                template = {
                    "rsi": {},
                    "symphony": {"evolution": {"flow": {}}},
                    "react": {"evolution": {}, "ttse": {}},
                    "memory": {},
                    "task_memory": {},
                    "modes": {"agent": {"memory": {}}},
                    "auto_recap": {},
                }
                (source / "jiuwenswarm/resources/config.yaml").write_text(yaml.safe_dump(template), encoding="utf-8")
                candidate = root / "candidate"
                (candidate / "config").mkdir(parents=True)
                (candidate / "prompts").mkdir()
                (candidate / "agent.yaml").write_text(
                    "mode: agent.work.normal\ntools: []\nskills: []\n", encoding="utf-8"
                )
                (candidate / "config/config.yaml").write_text("{}", encoding="utf-8")
                (candidate / "prompts/system.md").write_text("Answer.", encoding="utf-8")
                working = root / "task"
                working.mkdir()
                with (
                    patch.object(module, "ProcessRun", FakeRun),
                    patch.object(module, "verify_source", new_callable=AsyncMock),
                ):
                    adapter = module.JiuwenSwarmAdapter(
                        {
                            "api_key": "local-key",
                            "base_url": "http://127.0.0.1",
                            "model_name": "local-model",
                        },
                        source_dir=source,
                    )
                    if status == "cancelled":
                        with self.assertRaises(asyncio.CancelledError) as caught:
                            adapter.run_task(candidate, "test", working)
                        output, steps, usage, error = caught.exception.target_result
                        audit = list(working.glob("jw_*/adapter_result.json"))
                        self.assertEqual(len(audit), 1)
                        self.assertEqual(
                            json.loads(audit[0].read_text(encoding="utf-8"))["usage"]["total_tokens"],
                            7,
                        )
                    else:
                        output, steps, usage, error = adapter.run_task(candidate, "test", working)
                self.assertEqual(output, "42")
                self.assertEqual(usage.total_tokens, 7)
                self.assertTrue(usage.usage_unknown)
                self.assertEqual(sum(step["type"] == "upstream_record" for step in steps), 3)
                if status == "completed":
                    self.assertIsNone(error)
                else:
                    self.assertIsNotNone(error)


class AliasTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows junction regression")
    def test_liteagent_target_rejects_junction_root_before_resolving(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            link = root / "candidate"
            from _winapi import CreateJunction

            CreateJunction(str(RESOURCES), str(link))
            working = root / "work"
            working.mkdir()
            with patch("corsi.harness.liteagent.runtime.process.execute_candidate") as agent:
                agent.return_value.run = AsyncMock(
                    return_value=AgentResult(
                        output="42",
                        usage={
                            "model_calls": [
                                {
                                    "usage": {
                                        "prompt_tokens": 4,
                                        "completion_tokens": 2,
                                        "total_tokens": 6,
                                    }
                                }
                            ]
                        },
                    )
                )
                _, _, _, error = create_target({}).run_task(link, "Answer", working)
                self.assertIsNotNone(error)
                self.assertIn("junction", error)
                agent.assert_not_called()

    def workers(self, root):
        return (LiteAgentWorker({}), JiuwenSwarmWorker({}, source_dir=root))


class BuiltinTests(unittest.TestCase):
    def test_default_target_runs_shipped_runtime_and_preserves_usage(self):
        with provider() as (llm, requests), TemporaryDirectory() as temporary:
            target = create_target(llm, timeout=30)
            output, steps, usage, error = target.run_task(None, "What is 17 + 25?", Path(temporary))
            self.assertEqual((output, error, usage.total_tokens, usage.llm_calls), ("42", None, 6, 1))
            self.assertFalse(usage.usage_unknown)
            self.assertTrue(steps)
            self.assertEqual(len(requests), 1)
            names = [tool["function"]["name"] for tool in requests[0].get("tools", [])]
            self.assertNotIn("write_file", names)
            self.assertNotIn("list_files", names)
            self.assertNotIn("## Editing workspace", requests[0]["messages"][0]["content"])


def _native_target_config(tmp_path):
    return normalize_native(
        dict(
            backend="jiuwenswarm",
            source_dir=str(tmp_path),
            python_executable=sys.executable,
            prompt_profile="qa_text_v1",
            max_tokens=16384,
        ),
        tmp_path,
    )


@pytest.mark.unit
def test_profile_identity_is_frozen_and_rechecked_before_adapter_execution(tmp_path):
    frozen = _native_target_config(tmp_path)
    assert frozen["prompt_profile_identity"] == prompt_profile_identity("qa_text_v1")
    assert normalize_native(frozen, tmp_path) == frozen
    assert native_options(frozen)["allowed_tools"] == ()
    changed = deepcopy(frozen)
    changed["prompt_profile_identity"]["profile_version"] = "unknown"
    with pytest.raises(ValueError, match="identity changed"):
        normalize_native(changed, tmp_path)
    with pytest.raises(ValueError, match="identity changed"):
        native_options(changed)


@pytest.mark.parametrize(
    "finish_reason,cap,retries,kind",
    [
        pytest.param("max_output_tokens", 16, 1, "output_limit", id="output-limit-at-cap-does-not-retry"),
    ],
)
def test_target_failure_does_not_dispatch_again(
    tmp_path,
    monkeypatch,
    finish_reason,
    cap,
    retries,
    kind,
):
    store = SnapshotStore(tmp_path, FileRules(lambda _: True, "test"))
    snapshot = store.save(build_snapshot({"prompts/system.md": FileState(b"system")}))
    target = AgentTarget(
        tmp_path,
        "run",
        dict(
            backend="codex",
            max_tokens=16,
            max_retry_tokens=cap,
            failure_policy="score",
            container_image="fixture:image",
            model_only_network=True,
            trusted_model_gateway=True,
            upstream_stream=True,
            max_calls=3,
        ),
    )
    error = "Upstream Responses protocol error"
    trace = [dict(type="model_usage", finish_reason=finish_reason)]
    dispatched = []

    def adapter(llm, timeout):
        def run_task(*args, **kwargs):
            dispatched.append(llm["max_tokens"])
            return (
                "",
                trace,
                UsageStats(
                    prompt_tokens=20,
                    completion_tokens=3,
                    total_tokens=23,
                    llm_calls=1,
                ),
                error,
            )

        return SimpleNamespace(run_task=run_task)

    monkeypatch.setenv("OPENAI_API_KEY", "fixture-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://fixture.invalid/v1")
    monkeypatch.setenv("MODEL_NAME", "fixture")
    monkeypatch.setattr(target, "_adapter", adapter)
    benchmark = Benchmark()
    facts = []
    task = Task("question", "question", "test", {"prompt": "Return only 42."})
    from tests.support.benchmark import evaluation_prepared

    report = Evaluator(
        [task], target, benchmark, facts.append, prepared=evaluation_prepared(benchmark, [task])
    ).evaluate(
        run_id="run",
        evaluation_id="eval",
        snapshot_id=snapshot.snapshot_id,
        split="test",
        recovery=Recovery(max_retries=retries, initial_delay=0, max_delay=0),
    )

    assert dispatched == [16] and benchmark.calls == 0
    (call,) = report["items"][0]["calls"]
    failure = call["failure_facts"]["output"]
    assert failure["failure_kind"] == kind and failure["error"] == error
    assert failure["answer"] == "" and failure["usage"]["total_tokens"] == 23
    assert not any(fact["kind"] == "recovery" for fact in facts)
    assert report["failure_scored"] == 1 and report["metrics"]["score"] == 0
