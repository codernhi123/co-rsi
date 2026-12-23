# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Portable, model-free public CLI and packaged scenario behavior."""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from corsi.cli import main
from corsi.harness.jiuwenswarm.environment import (
    SOURCES,
    _fetch_source,
    _inputs,
    _source_cache_checkout,
    load_environment,
)


class SourceFetchTests(unittest.TestCase):
    def test_source_cache_prefers_component_checkouts_for_shared_upstream(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            mirror = root / "agent-protocol"
            mirror.mkdir()
            for role, path in (("a4p", "agent-protocol-a4p"), ("intelli-router", "agent-protocol-router")):
                reference = dict(path=f"RSI/code/{path}", url="https://example.test/agent-protocol.git")
                component = root / path
                component.mkdir()
                with self.subTest(role=role):
                    self.assertEqual(_source_cache_checkout(root, role, reference), component)
                    component.rmdir()
                    self.assertEqual(_source_cache_checkout(root, role, reference), mirror)

    def test_timeout_removes_its_shallow_lock_before_retry(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary)
            lock = source / ".git/shallow.lock"
            lock.parent.mkdir()
            attempts = []

            def fetch(*args, **kwargs):
                self.assertFalse(lock.exists())
                attempts.append(args)
                if len(attempts) == 1:
                    lock.touch()
                    raise TimeoutError()

            with patch("corsi.harness.jiuwenswarm.environment._git", side_effect=fetch):
                with redirect_stderr(io.StringIO()):
                    _fetch_source(source, "jiuwenswarm", "https://example.test/repo", "pinned", cancelled=lambda: False)
            self.assertEqual(len(attempts), 2)
            self.assertFalse(lock.exists())

    def test_fetch_preserves_preexisting_lock(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary)
            lock = source / ".git/shallow.lock"
            lock.parent.mkdir()
            lock.touch()
            with patch("corsi.harness.jiuwenswarm.environment._git") as git:
                with self.assertRaisesRegex(RuntimeError, "pre-existing Git shallow lock"):
                    _fetch_source(source, "jiuwenswarm", "https://example.test/repo", "pinned", cancelled=lambda: False)
                git.assert_not_called()
            self.assertTrue(lock.exists())

class AgentDeliveryTests(unittest.TestCase):
    def cli(self, *arguments):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(list(arguments))
        return code, stdout.getvalue(), stderr.getvalue()

    def test_missing_backend_is_an_offline_diagnostic(self):
        code, output, _ = self.cli("agent", "check", "--backend", "jiuwenswarm", "--format", "json")
        self.assertEqual(code, 1)
        self.assertIn("managed --environment", " ".join(json.loads(output)["issues"]))

    def test_backend_metadata_loads_without_probe_and_rejects_redirected_interpreter(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            interpreter = root / "venv/bin/python"
            interpreter.parent.mkdir(parents=True)
            interpreter.touch()
            data = dict(
                inputs=_inputs(),
                backend="jiuwenswarm",
                packages=dict.fromkeys(SOURCES.values(), "fixture"),
                python_executable=str(interpreter),
                source_dir=str(root / "sources/jiuwenswarm"),
            )
            metadata = root / "backend.json"
            metadata.write_text(json.dumps(data))
            with patch(
                "corsi.harness.jiuwenswarm.environment._probe",
                side_effect=AssertionError("probe started"),
            ):
                self.assertEqual(load_environment(root), data)
                metadata.write_text(json.dumps(dict(data, python_executable="/another/python")))
                with self.assertRaisesRegex(ValueError, "paths changed"):
                    load_environment(root)

    def test_backend_probe_ignores_runner_pythonpath(self):
        from corsi.harness.jiuwenswarm.environment import _probe

        with tempfile.TemporaryDirectory() as temporary:
            metadata = Path(temporary) / "corsi_foreign_test-1.0.dist-info"
            metadata.mkdir()
            (metadata / "METADATA").write_text("Name: corsi-foreign-test\nVersion: 1.0\n")
            with patch.dict(os.environ, PYTHONPATH=temporary):
                observed = _probe(sys.executable)
            self.assertNotIn("corsi-foreign-test", observed["packages"])


class AsyncManagedBackendTests(unittest.IsolatedAsyncioTestCase):
    async def test_managed_preflight_completes_before_credentials_are_read(self):
        from corsi.adapters.worker.client import AgentClient
        from corsi.harness.jiuwenswarm.environment import _probe

        with tempfile.TemporaryDirectory() as temporary:
            client = AgentClient(
                backend="jiuwenswarm",
                environment=temporary,
                source_dir=temporary,
                python_executable=sys.executable,
            )

            def preflight(directory):
                self.assertEqual(_probe(sys.executable)["python"], list(sys.version_info[:2]))
                return client.config

            with (
                patch(
                    "corsi.harness.jiuwenswarm.environment.check_environment", side_effect=preflight
                ) as check_environment,
                patch.dict(os.environ, OPENAI_API_KEY=""),
            ):
                with self.assertRaisesRegex(ValueError, "api_key_env"):
                    await client.invoke(instruction="no model call")
            check_environment.assert_called_once_with(client.config["environment"])


if __name__ == "__main__":
    unittest.main()
