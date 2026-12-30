# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Build-only, network-disabled probe at the pinned SDK's HTTP boundary."""

import json
import os
import subprocess
from pathlib import Path
from unittest import TestCase

ROOT = Path("/opt/jiuwenswarm")


def capture(request):
    body = json.loads(request.content)
    checks = TestCase()
    checks.assertEqual(str(request.url), "http://gateway.invalid/v1/chat/completions")
    checks.assertEqual(request.headers["authorization"], "Bearer offline")
    checks.assertEqual(body["model"], "office-probe")
    checks.assertEqual(
        [m["content"] for m in body["messages"] if m["role"] == "system"],
        [Path("/workspace/prompts/system.md").read_text()],
    )
    checks.assertTrue(any(m["role"] == "user" and "office-instruction" in str(m["content"]) for m in body["messages"]))
    checks.assertLessEqual({"bash", "read_file", "write_file"}, {tool["function"]["name"] for tool in body["tools"]})
    # Stop before transport. The real runner must propagate this distinct nonzero exit.
    os.write(2, b"probe failure: offline")
    os._exit(73)


def _snapshot(workspace):
    return {path: path.read_bytes() if path.is_file() else None for path in workspace.rglob("*")}


def probe():
    checks = TestCase()
    env = dict(
        os.environ,
        OPENAI_BASE_URL="http://gateway.invalid/v1",
        OPENAI_API_KEY="offline",
        OPENAI_MODEL="office-probe",
    )
    site = ROOT / "venv/lib/python3.12/site-packages/office_probe.pth"
    workspace = Path("/workspace")
    checks.assertEqual(Path.cwd(), workspace)
    checks.assertEqual(_snapshot(workspace), {})
    prompt = workspace / "prompts/system.md"
    prompt.parent.mkdir()
    instruction = workspace / "instruction.md"
    instruction.write_text("office-instruction")
    site.write_text(f"import runpy; runpy.run_path({__file__!r}, run_name='office_hook')\n")
    try:
        for candidate in ("office-A", "office-B"):
            if candidate == "office-B":
                # Synthetic task files on the build-only tmpfs must survive untouched.
                (workspace / "daily_memory").mkdir()
                (workspace / "daily_memory/notes.md").write_text("task notes")
                (workspace / "memory.db").write_bytes(b"task database")
            prompt.write_text(candidate)
            before = _snapshot(workspace)
            result = subprocess.run(
                [ROOT / "run-sandbox"], env=env, timeout=120, check=False, capture_output=True
            )
            checks.assertEqual(result.returncode, 73, result.stderr)
            checks.assertIn(b"probe failure: [redacted]", result.stderr)
            checks.assertEqual(_snapshot(workspace), before)
    finally:
        site.unlink()


if __name__ == "__main__":
    probe()
elif __name__ == "office_hook":
    import httpx

    def intercept(self, request, **kwargs):
        try:
            capture(request)
        except Exception as exc:
            os.write(2, f"Probe failed: {exc}\n".encode())
            os._exit(74)

    httpx.Client.send = httpx.AsyncClient.send = intercept
