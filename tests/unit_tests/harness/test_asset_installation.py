# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Portable, model-free public CLI and packaged scenario behavior."""

import io
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from corsi.cli import main
from tests.unit_tests.harness.smoke_recipe import FIXTURES, prepare


class AgentDeliveryTests(unittest.TestCase):
    def cli(self, *arguments):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(list(arguments))
        return code, stdout.getvalue(), stderr.getvalue()

    def test_installed_hardlinked_assets_are_copied_without_changing_cache(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            scene = root / "package"
            shutil.copytree(FIXTURES, scene)
            seed = scene / "seed_liteagent/prompts/system.md"
            before = seed.read_bytes()
            os.link(seed, root / "cache-object")
            with patch("tests.unit_tests.harness.smoke_recipe.FIXTURES", scene):
                prepare(root / "prepared")
            (root / "prepared/source/prompts/system.md").write_bytes(b"candidate")
            self.assertEqual(seed.read_bytes(), before)
            self.assertEqual((root / "cache-object").read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
