# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Portable component checks; no POSIX durability or Runner claim is made."""

import asyncio
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from corsi.adapters.target.harness.legacy import SnapshotHarness
from corsi.contracts.benchmark import AdapterError, Task
from corsi.contracts.models import FileState, ScopeSpec
from corsi.substrate.metering.external_usage import UsageStats
from corsi.substrate.preparation import ScoringContext
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.storage.snapshot_store import (
    CandidateDirectory,
    FileRules,
    SnapshotStore,
    build_snapshot,
)
from tests.support.benchmarks.reference_answer import ReferenceAnswerBenchmark
from tests.support.formal_agent_components_fixtures import ArtifactSink
from tests.support.paths import PROJECT


class FormalAgentComponents(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def candidate(self):
        root = self.root / "candidate"
        (root / "prompts").mkdir(parents=True)
        (root / "prompts/system.md").write_bytes(b"before")
        (root / "readme.txt").write_bytes(b"readonly")
        (root / "secret.txt").write_bytes(b"no_access")
        scope = ScopeGuard(ScopeSpec(("prompts/system.md",), ("readme.txt",), ("secret.txt",)))
        return CandidateDirectory(root, "parent", scope)

    def worker(self, action, *, unknown=False):
        class Worker:
            records = []

            def edit(self, root, instruction, scope):
                if (root / "secret.txt").exists():
                    raise AssertionError("NoAccess data leaked")
                action(root)
                self.records.append(
                    dict(
                        execution_completed=True,
                        committed=True,
                        error=None,
                        usage=UsageStats(llm_calls=1, usage_unknown=unknown),
                    )
                )

        return Worker()

    def benchmark(self):
        scene = PROJECT / "tests/fixtures/harness/tasks"
        config = ReferenceAnswerBenchmark.resolve_config(dict(train="train.jsonl", val="val.jsonl"), base_dir=scene)
        prepared = ReferenceAnswerBenchmark.prepare(config, ArtifactSink(self.root))
        context = ScoringContext(
            prepared,
            config,
            directory=self.root,
            run_id="test-run",
            root_id="root",
        )
        return prepared, ReferenceAnswerBenchmark.create(prepared, context)

    def target_call(self, *, unknown=False, error=None, cancel=False):
        store = SnapshotStore(self.root, FileRules(lambda _: True, "test"))
        parent = store.save(build_snapshot({"prompts/system.md": FileState(b"parent")}))
        child = store.save(build_snapshot({"prompts/system.md": FileState(b"candidate")}, parent=parent))
        target = SnapshotHarness(self.root, "test-run", {})
        task = Task("public-task", "content", "train", dict(prompt="question"))
        usage = UsageStats(prompt_tokens=3, completion_tokens=2, total_tokens=5, llm_calls=1, usage_unknown=unknown)
        observed = {}

        def run(adapter, resources, prompt, working, ctx=None):
            observed["prompt"] = (resources / "prompts/system.md").read_bytes()
            observed["resources"], observed["working"] = resources, Path(working)
            self.assertEqual(prompt, "question")
            self.assertNotEqual(resources, Path(working))
            result = ("42", [], usage, error)
            if cancel:
                exc = asyncio.CancelledError()
                exc.target_result = result
                raise exc
            return result

        with (
            patch.dict(
                os.environ,
                dict(
                    OPENAI_API_KEY="fake-key",
                    OPENAI_BASE_URL="http://fake",
                    MODEL_NAME="fake-model",
                ),
            ),
            patch("corsi.adapters.target.agent.Archive", ArtifactSink),
            patch("corsi.harness.liteagent.runner.LiteAgentAdapter.run_task", run),
        ):
            try:
                value = target.execute(child.snapshot_id, task, timeout=2)
            except AdapterError as exc:
                value = exc
        self.assertEqual(observed["prompt"], b"candidate")
        self.assertFalse(observed["resources"].exists())
        self.assertFalse(observed["working"].exists())
        return value, child

    def test_target_executes_requested_snapshot_and_persists_output(self):
        value, child = self.target_call()
        self.assertEqual(value["output"]["snapshot_id"], child.snapshot_id)
        self.assertEqual(value["token_usage"]["usage"], dict(input_tokens=3, output_tokens=2))
        evidence = json.loads((self.root / value["artifacts"][0]["path"]).read_bytes())
        self.assertEqual(evidence["answer"], "42")
        self.assertTrue(evidence["external_usage_complete"])

    def test_unknown_usage_is_fatal_with_observed_counters(self):
        error, _ = self.target_call(unknown=True)
        self.assertIsInstance(error, AdapterError)
        self.assertTrue(error.fatal)
        self.assertFalse(error.facts["output"]["external_usage_complete"])
        self.assertEqual(error.facts["token_usage"]["usage"]["input_tokens"], 3)

    def test_execution_failure_is_fatal(self):
        error, _ = self.target_call(error="failed")
        self.assertIsInstance(error, AdapterError)
        self.assertTrue(error.fatal)

    def test_cancel_preserves_artifact_and_observed_usage(self):
        error, _ = self.target_call(unknown=True, cancel=True)
        self.assertIsInstance(error, AdapterError)
        self.assertTrue(error.cancelled)
        self.assertEqual(error.facts["token_usage"]["usage"]["output_tokens"], 2)
        (artifact,) = error.facts["artifacts"]
        path = self.root / artifact["path"]
        self.assertTrue(path.is_file(), f"Cancelled target output is missing: {path}")
        self.assertEqual(json.loads(path.read_bytes()), error.facts["output"])


if __name__ == "__main__":
    unittest.main()
