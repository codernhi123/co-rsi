# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real native shell and filesystem alias regressions, without model requests."""

import asyncio
import importlib.util
import json
import os
import shlex
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from corsi.harness.liteagent import RESOURCES
from corsi.substrate.process.supervision import ProcessRun, process_alive

spec = importlib.util.spec_from_file_location("_native_shell_test", RESOURCES / "tools/shell.py")


shell = importlib.util.module_from_spec(spec)
spec.loader.exec_module(shell)


class ShellTests(unittest.IsolatedAsyncioTestCase):
    async def call(self, command, timeout=10):
        with TemporaryDirectory() as temporary:
            return json.loads(
                await shell.shell(
                    {"command": command, "timeout": timeout},
                    SimpleNamespace(context=SimpleNamespace(working_dir=Path(temporary))),
                )
            )

    async def test_output_unicode_stderr_exit_code_and_bounds(self):
        marker = "\u6d4b\u8bd5\u5b8c\u6210"
        command = (
            f"Write-Output '{marker}'; [Console]::Error.WriteLine('ERR_OK'); exit 7"
            if os.name == "nt"
            else f"printf '{marker}\\n'; printf 'ERR_OK\\n' >&2; exit 7"
        )
        result = await self.call(command)
        self.assertEqual(result["exit_code"], 7)
        self.assertIn(marker, result["output"])
        self.assertIn("ERR_OK", result["output"])
        self.assertFalse(result["timed_out"])

        bounded = await self.call("[Console]::Write(('x' * 100000))" if os.name == "nt" else "printf '%100000s' x")
        self.assertTrue(bounded["truncated"])
        self.assertEqual(len(bounded["output"].encode()), 32768)

    async def test_timeout_cleans_scope(self):
        observed = []

        class Observed(ProcessRun):
            def __init__(self):
                super().__init__()
                observed.append(self)

        with patch.object(shell, "ProcessRun", Observed):
            result = await self.call("Start-Sleep -Seconds 60" if os.name == "nt" else "sleep 60", timeout=0.8)
        self.assertTrue(result["timed_out"])
        self.assertTrue(observed[0].state["scope_closed"])
        self.assertTrue(observed[0].state["process_exited"])

    async def test_repeated_cancellation_waits_for_shell_cleanup(self):
        observed = []

        class Observed(ProcessRun):
            def __init__(self):
                super().__init__()
                observed.append(self)

        with patch.object(shell, "ProcessRun", Observed):
            task = asyncio.create_task(self.call("Start-Sleep -Seconds 60" if os.name == "nt" else "sleep 60"))
            while not observed or observed[0].communication is None:
                await asyncio.sleep(0.01)
            for _ in range(3):
                task.cancel()
                await asyncio.sleep(0)
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(observed[0].state["scope_closed"])
        self.assertTrue(observed[0].state["process_exited"])

    async def test_background_descendant_is_reaped_after_normal_exit(self):
        code = (
            "import subprocess,sys,json; p=subprocess.Popen([sys.executable,'-c','import "
            "time; time.sleep(60)']); print(json.dumps({'child':p.pid}),flush=True)"
        )
        if os.name == "nt":
            executable = sys.executable.replace("'", "''")
            command = "& '" + executable + "' -c '" + code.replace("'", "''") + "'"
        else:
            command = shlex.join([sys.executable, "-c", code])
        result = await self.call(command)
        self.assertEqual(result["exit_code"], 0)
        pid = json.loads(result["output"])["child"]
        self.assertFalse(process_alive(pid))

    async def test_no_change_timeout_rejected_without_persistent_shell(self):
        with TemporaryDirectory() as temporary:
            with self.assertRaisesRegex(ValueError, "persistent_shell"):
                await shell.shell(
                    {"command": "echo ok", "no_change_timeout": 1.0},
                    SimpleNamespace(context=SimpleNamespace(working_dir=Path(temporary))),
                )


if __name__ == "__main__":
    unittest.main()
