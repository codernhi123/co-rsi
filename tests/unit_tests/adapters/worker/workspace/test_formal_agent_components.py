# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Portable component checks; no POSIX durability or Runner claim is made."""

import asyncio
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from corsi.adapters.target.harness.legacy import SnapshotHarness
from corsi.adapters.worker.workspace.candidate_bridge import edit_candidate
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

    def test_capability_write_and_no_access_file_exclusion(self):
        candidate = self.candidate()
        worker = self.worker(lambda root: (root / "prompts/system.md").write_bytes(b"after"))
        self.assertEqual(edit_candidate(candidate, worker, "edit"), ("prompts/system.md",))
        self.assertEqual(candidate.read_bytes("prompts/system.md"), b"after")
        self.assertEqual((candidate.path / "secret.txt").read_bytes(), b"no_access")

    def assert_worker_edit_rejected(self, extra_edit, reason, *, unknown=False):
        candidate = self.candidate()

        def action(root):
            (root / "prompts/system.md").write_bytes(b"after")
            extra_edit(root)

        with self.assertRaisesRegex(ValueError, reason):
            edit_candidate(candidate, self.worker(action, unknown=unknown), "edit")
        self.assertEqual(candidate.read_bytes("prompts/system.md"), b"before")

    def test_readonly_edit_never_writes_back(self):
        self.assert_worker_edit_rejected(
            lambda root: (root / "readme.txt").write_bytes(b"bad"),
            "readonly file",
        )

    def test_added_file_never_writes_back(self):
        self.assert_worker_edit_rejected(
            lambda root: (root / "new.txt").write_bytes(b"bad"),
            "cannot add or delete files",
        )

    def test_deleted_file_never_writes_back(self):
        self.assert_worker_edit_rejected(
            lambda root: (root / "readme.txt").unlink(),
            "cannot add or delete files",
        )

    def test_unknown_usage_never_writes_back(self):
        self.assert_worker_edit_rejected(lambda _: None, "execution or billing is incomplete", unknown=True)

    def test_no_change(self):
        self.assertEqual(edit_candidate(self.candidate(), self.worker(lambda _: None), "edit"), ())

    def test_concurrent_change_is_not_overwritten(self):
        candidate = self.candidate()

        def action(root):
            (root / "prompts/system.md").write_bytes(b"after")
            candidate.write_bytes("prompts/system.md", b"concurrent")

        with self.assertRaisesRegex(ValueError, "concurrently"):
            edit_candidate(candidate, self.worker(action), "edit")
        self.assertEqual(candidate.read_bytes("prompts/system.md"), b"concurrent")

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


if __name__ == "__main__":
    unittest.main()
