# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real native shell and filesystem alias regressions, without model requests."""

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from corsi.adapters.worker.jiuwenswarm import JiuwenSwarmWorker
from corsi.adapters.worker.liteagent import LiteAgentWorker
from corsi.adapters.worker.workspace.staging import ScopeSpec
from corsi.harness.jiuwenswarm import load_agent_resources


class AliasTests(unittest.TestCase):
    def test_first_file_partial_write_is_audited_for_both_workers(self):
        for kind in ("liteagent", "jiuwenswarm"):
            with self.subTest(worker=kind), TemporaryDirectory() as temporary:
                root = Path(temporary).resolve()
                (root / "editable.txt").write_text("original", encoding="utf-8")
                worker = LiteAgentWorker({}) if kind == "liteagent" else JiuwenSwarmWorker({}, source_dir=root)
                invoke_name = "invoke_record" if kind == "liteagent" else "_invoke"

                async def edit_stage(*args, **kwargs):
                    stage = args[0] if isinstance(args[0], Path) else (args[2] if isinstance(args[1], dict) else args[1])
                    (stage / "editable.txt").write_bytes(b"updated")

                original_write = Path.write_bytes

                def fail_after_partial_write(path, content, *, root=root, original_write=original_write):
                    if path == root / "editable.txt":
                        original_write(path, b"partial")
                        raise OSError("injected partial write")
                    return original_write(path, content)

                with (
                    patch.object(worker, invoke_name, side_effect=edit_stage),
                    patch.object(Path, "write_bytes", fail_after_partial_write),
                ):
                    with self.assertRaises(RuntimeError):
                        worker.edit(root, "Edit", ScopeSpec(["editable.txt"], [], []))
                record = worker.records[-1]
                self.assertFalse(record["committed"])
                self.assertEqual(record["written_paths"], [])
                self.assertEqual(record["write_attempted_paths"], ["editable.txt"])
                self.assertEqual(record["partial_write_paths"], ["editable.txt"])
                self.assertTrue(record["partial_writeback"])
                self.assertEqual((root / "editable.txt").read_bytes(), b"partial")

    def test_delete_and_create_writeback_audit_handles_missing_file_accurately(self):
        original_unlink = Path.unlink
        original_write = Path.write_bytes

        # Delete fails before unlinking: file still exists, so NOT a partial writeback.
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            (root / "victim.txt").write_bytes(b"keep")
            worker = LiteAgentWorker({}, scoped_edits=True)

            async def remove_stage(*args, **kwargs):
                stage = args[0] if isinstance(args[0], Path) else (args[2] if isinstance(args[1], dict) else args[1])
                original_unlink(stage / "victim.txt")

            def fail_root_unlink(path, *args, **kwargs):
                if path == root / "victim.txt":
                    raise OSError("unlink failed")
                return original_unlink(path, *args, **kwargs)

            with (
                patch.object(worker, "invoke_record", side_effect=remove_stage),
                patch.object(Path, "unlink", fail_root_unlink),
            ):
                with self.assertRaises(RuntimeError):
                    worker.edit(root, "Delete", ScopeSpec(["victim.txt"], [], []))
            record = worker.records[-1]
            self.assertFalse(record.get("partial_writeback", False))
            self.assertEqual(record.get("partial_write_paths", []), [])

        # Create fails before writing bytes: file absent, so NOT partial_writeback and NOT writeback_uncertain.
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            worker = LiteAgentWorker({}, scoped_edits=True)

            async def create_stage(*args, **kwargs):
                stage = args[0] if isinstance(args[0], Path) else (args[2] if isinstance(args[1], dict) else args[1])
                original_write(stage / "created.txt", b"new")

            def fail_root_write(path, content):
                if path == root / "created.txt":
                    raise OSError("create failed")
                return original_write(path, content)

            with (
                patch.object(worker, "invoke_record", side_effect=create_stage),
                patch.object(Path, "write_bytes", fail_root_write),
            ):
                with self.assertRaises(RuntimeError):
                    worker.edit(root, "Create", ScopeSpec(["created.txt"], [], []))
            record = worker.records[-1]
            self.assertFalse(record.get("partial_writeback", False))
            self.assertFalse(record.get("writeback_uncertain", False))

    def workers(self, root):
        return (LiteAgentWorker({}), JiuwenSwarmWorker({}, source_dir=root))

    def test_hardlinks_cannot_optimize_no_access_or_external_files(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            outside = root / "outside.txt"
            outside.write_text("original", encoding="utf-8")
            checkout = root / "checkout"
            checkout.mkdir()
            os.link(outside, checkout / "editable.txt")
            os.link(outside, checkout / "no_access.txt")
            for worker in self.workers(root):
                with self.subTest(worker=type(worker).__name__):
                    invoke_name = "invoke_record" if isinstance(worker, LiteAgentWorker) else "_invoke"
                    with patch.object(worker, invoke_name, new_callable=AsyncMock) as invoke:
                        with self.assertRaisesRegex(ValueError, "Hard-linked"):
                            worker.edit(checkout, "edit", ScopeSpec(["editable.txt"], [], ["no_access.txt"]))
                        invoke.assert_not_awaited()
                    self.assertFalse(worker.records[-1]["committed"])
                    self.assertEqual(outside.read_text(), "original")
                    self.assertEqual((checkout / "no_access.txt").read_text(), "original")

    @unittest.skipUnless(os.name == "nt", "Windows junction regression")
    def test_junction_worker_roots_and_skill_directories_are_rejected(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            outside = root / "outside"
            outside.mkdir()
            (outside / "SKILL.md").write_text(
                "---\nname: calibration\ndescription: Example\n---\nBody", encoding="utf-8"
            )
            candidate = root / "candidate"
            (candidate / "skills").mkdir(parents=True)
            from _winapi import CreateJunction

            CreateJunction(str(outside), str(candidate / "skills/calibration"))
            (candidate / "agent.yaml").write_text(
                "mode: agent.work.normal\ntools: [read_file]\nskills: [calibration]\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "junction"):
                load_agent_resources(candidate, {"read_file"})
            for worker in self.workers(root):
                with (
                    self.subTest(worker=type(worker).__name__),
                    self.assertRaisesRegex(ValueError, "junction"),
                ):
                    worker.edit(candidate / "skills/calibration", "edit", ScopeSpec(["SKILL.md"], [], []))


if __name__ == "__main__":
    unittest.main()
