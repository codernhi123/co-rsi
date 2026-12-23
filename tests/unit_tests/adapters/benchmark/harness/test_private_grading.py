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
from corsi.kernel.evaluation.evaluator import _execution_result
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
        context = ScoringContext(prepared, config, directory=self.root, run_id="run", root_id="root")
        return prepared, ReferenceAnswerBenchmark.create(prepared, context)

    def test_benchmark_private_answers_and_exact_json_grading(self):
        prepared, benchmark = self.benchmark()
        self.assertEqual(len(prepared["tasks"]), 4)
        self.assertEqual({task["split"] for task in prepared["tasks"]}, {"train", "val"})
        self.assertTrue(all(set(task["public_input"]) == {"prompt"} for task in prepared["tasks"]))
        for raw, answer in zip(prepared["tasks"], ("42", "2.5", "false", '{"name": "Lin"}'), strict=True):
            task = Task(**raw)
            receipt = dict(
                status="completed",
                elapsed=0.0,
                answer=answer,
                token_usage=dict(complete=True),
                output=dict(
                    task_id=task.task_id,
                    content_id=task.content_id,
                    repetition=0,
                    answer=answer,
                ),
            )
            output = _execution_result(receipt, task, "root", SnapshotHarness)
            self.assertEqual(benchmark.grade(task, output, timeout=1)["scores"], dict(correct=1))
        self.assertEqual(prepared["conditions"]["metrics"]["tokens"]["source"], "observed_execution_tokens")
        output["answer"] = '{"name":"Lin","name":"Lin"}'
        self.assertEqual(benchmark.grade(task, output, timeout=1)["scores"]["correct"], 0)
        receipt["token_usage"]["complete"] = False
        with self.assertRaisesRegex(AdapterError, "usage"):
            _execution_result(receipt, task, "root", SnapshotHarness)

    def test_benchmark_rejects_private_artifact_tampering(self):
        prepared, benchmark = self.benchmark()
        answers = prepared["conditions"]["grading"]["answers"]
        (self.root / answers["path"]).write_text("{}")
        with self.assertRaises(AdapterError):
            benchmark.grade(Task(**prepared["tasks"][0]), {}, timeout=1)

    def test_benchmark_rejects_duplicate_split_content(self):
        row = dict(task_id="one", group="one", prompt="same", expected="42")
        first, second = self.root / "train.jsonl", self.root / "val.jsonl"
        first.write_text(json.dumps(row))
        second.write_text(json.dumps(dict(row, task_id="two", group="two")))
        config = ReferenceAnswerBenchmark.resolve_config(dict(train=str(first), val=str(second)), base_dir=self.root)
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            ReferenceAnswerBenchmark.prepare(config, ArtifactSink(self.root))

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


if __name__ == "__main__":
    unittest.main()
