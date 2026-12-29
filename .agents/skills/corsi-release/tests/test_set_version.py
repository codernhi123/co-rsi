# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline unit tests for the corsi-release set_version helper."""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "set_version.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("corsi_set_version", SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load set_version module from {SCRIPT_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


MOD = _load_module()

_SAMPLE_INIT = '__version__ = "0.1.0.dev0"\n'
_SAMPLE_PYPROJECT = (
    "[project]\n"
    'name = "corsi"\n'
    'dynamic = ["version"]\n\n'
    "[tool.corsi.dependencies]\n"
    'mode = "develop"\n\n'
    "[tool.corsi.dependencies.develop]\n"
    'openjiuwen = { ref = "agent-core/develop" }\n'
)


def _seed_repo(root: Path) -> None:
    (root / "corsi").mkdir(parents=True)
    (root / "scripts").mkdir(parents=True)
    (root / "corsi" / "__init__.py").write_text(_SAMPLE_INIT, encoding="utf-8", newline="\n")
    (root / "pyproject.toml").write_text(_SAMPLE_PYPROJECT, encoding="utf-8", newline="\n")
    (root / "uv.lock").write_text("version = 1\n# unchanged\n", encoding="utf-8", newline="\n")
    (root / "scripts" / "dependency_mode.py").write_text("# stub\n", encoding="utf-8", newline="\n")


class TestSetVersion(unittest.TestCase):
    """Verify PEP 440 validation, mode coupling, LF endings, and uv.lock preservation."""

    def test_release_and_rc_and_dev_updates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _seed_repo(root)
            with mock.patch.object(MOD.subprocess, "run") as run_mock:
                rc = MOD.main(["--root", str(root), "--version", "0.1.0"])
            self.assertEqual(rc, 0)
            run_mock.assert_called_once()
            called_argv = run_mock.call_args.args[0]
            self.assertEqual(called_argv[-3:], ["--check", "--mode", "release"])
            init_bytes = (root / "corsi" / "__init__.py").read_bytes()
            pyproject_bytes = (root / "pyproject.toml").read_bytes()
            self.assertNotIn(b"\r\n", init_bytes)
            self.assertNotIn(b"\r\n", pyproject_bytes)
            self.assertIn(b'__version__ = "0.1.0"', init_bytes)
            self.assertIn(b'mode = "release"', pyproject_bytes)
            self.assertEqual((root / "uv.lock").read_text(encoding="utf-8"), "version = 1\n# unchanged\n")

            MOD.main(["--root", str(root), "--version", "0.1.0rc1", "--skip-check"])
            self.assertIn('__version__ = "0.1.0rc1"', (root / "corsi" / "__init__.py").read_text(encoding="utf-8"))
            self.assertIn('mode = "release"', (root / "pyproject.toml").read_text(encoding="utf-8"))

            MOD.main(["--root", str(root), "--version", "0.2.0.dev0", "--skip-check"])
            self.assertIn('__version__ = "0.2.0.dev0"', (root / "corsi" / "__init__.py").read_text(encoding="utf-8"))
            self.assertIn('mode = "develop"', (root / "pyproject.toml").read_text(encoding="utf-8"))

    def test_invalid_inputs_leave_files_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _seed_repo(root)
            for argv in (
                ["--root", str(root), "--version", "v0.1.0"],
                ["--root", str(root), "--version", "not-a-version"],
                ["--root", str(root), "--version", "0.1.0.dev0", "--mode", "release"],
                ["--root", str(root), "--version", "0.1.0", "--mode", "develop"],
            ):
                with self.assertRaises(ValueError):
                    MOD.main(argv)
            self.assertEqual((root / "corsi" / "__init__.py").read_text(encoding="utf-8"), _SAMPLE_INIT)
            self.assertEqual((root / "pyproject.toml").read_text(encoding="utf-8"), _SAMPLE_PYPROJECT)
            self.assertEqual((root / "uv.lock").read_text(encoding="utf-8"), "version = 1\n# unchanged\n")


if __name__ == "__main__":
    unittest.main()
