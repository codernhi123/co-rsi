# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""HTTP round-trip tests for standalone RSI Lab /api/interactive/* ACP routes."""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from corsi.lab.server import make_server

_WORKTREE_ROOT = str(Path(__file__).resolve().parents[4])

_ACP_SERVER = """
import asyncio
from corsi.substrate.acp import ACPServer

class Backend:
    async def new_session(self, cwd, mcp_servers):
        return "sess-lab-2"

    async def prompt(self, session_id, text, emit_update, request_permission):
        if "SLOW" in text:
            await asyncio.sleep(0.6)
        await emit_update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "ECHO:" + text}})
        return {"stopReason": "end_turn"}

    async def cancel(self, session_id):
        return None

asyncio.run(ACPServer(Backend(), agent_capabilities={"loadSession": False}).serve())
"""


def _acp_argv() -> list[str]:
    return [sys.executable, "-u", "-c", _ACP_SERVER]


@pytest.mark.unit
def test_lab_interactive_status_recipe_busy_409_switch_and_escape(tmp_path):
    workspace = tmp_path / "lab-ws"
    workspace.mkdir()
    recipe = workspace / "recipe.yaml"
    recipe.write_text("name: lab-acp\nloop:\n  max_attempts: 1\n", encoding="utf-8")
    outside = tmp_path / "outside.yaml"
    outside.write_text("name: escape\n", encoding="utf-8")
    outside_run = tmp_path / "outside-run"
    outside_run.mkdir()

    server = make_server(workspace, port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"

    def _call(method: str, path: str, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15.0) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    try:
        st, meta = _call("GET", "/api/meta")
        assert st == 200 and meta["capabilities"]["assistant"] is True
        assert meta["capabilities"]["planners"]["default"] == "liteagent"

        st, initial = _call("GET", "/api/interactive/status")
        assert st == 200 and initial["active"] is False and initial["busy"] is False
        assert initial["recipe"]["attached"] is False

        # Unattached GET /recipe returns 200 attached=false instead of crashing with 400.
        st, unattached = _call("GET", "/api/interactive/recipe")
        assert st == 200 and unattached["attached"] is False

        # Attach via POST /recipe
        st, attached = _call("POST", "/api/interactive/recipe", {"recipe_path": "recipe.yaml"})
        assert st == 200 and attached["attached"] is True
        sha = attached["sha256"]

        # Reject path escapes on start & records
        st, bad_start = _call("POST", "/api/interactive/start", {"recipe_path": str(outside), "inject_corsi_mcp": False})
        assert st == 400 and "escapes" in bad_start["error"]
        st, bad_records = _call("GET", f"/api/interactive/records?run_dir={outside_run}")
        assert st == 400 and "escapes" in bad_records["error"]

        # Start session & verify events returned
        st, started = _call(
            "POST",
            "/api/interactive/start",
            {
                "recipe_path": "recipe.yaml",
                "command": _acp_argv(),
                "env": {"PYTHONPATH": _WORKTREE_ROOT},
                "inject_corsi_mcp": False,
                "harness": "echo-acp",
            },
        )
        assert st == 200 and started["harness"] == "echo-acp"

        st, turn = _call("POST", "/api/interactive/turn", {"text": "hello"})
        assert st == 200 and turn["output_text"] == "ECHO:hello"
        assert isinstance(turn["events"], list) and len(turn["events"]) >= 1

        # Concurrent turn while busy returns HTTP 409
        slow_result: list[tuple[int, dict]] = []
        worker = threading.Thread(
            target=lambda: slow_result.append(_call("POST", "/api/interactive/turn", {"text": "SLOW"}))
        )
        worker.start()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            st_s, snap = _call("GET", "/api/interactive/status")
            if st_s == 200 and snap["busy"]:
                break
            time.sleep(0.02)
        st_busy, busy_resp = _call("POST", "/api/interactive/turn", {"text": "CONCURRENT"})
        worker.join(timeout=5.0)
        assert st_busy == 409 and busy_resp["success"] is False
        assert slow_result and slow_result[0][0] == 200

        # CAS edit & 409 conflict
        st, saved = _call(
            "POST",
            "/api/interactive/recipe",
            {"expected_sha256": sha, "patch": {"loop": {"max_attempts": 2}}, "validate": False},
        )
        assert st == 200 and saved["status"] == "updated"
        st, conflict = _call(
            "POST",
            "/api/interactive/recipe",
            {"expected_sha256": sha, "patch": {"loop": {"max_attempts": 9}}, "validate": False},
        )
        assert st == 409 and conflict["status"] == "hash_conflict"

        # Switch harness
        st, switched = _call(
            "POST",
            "/api/interactive/switch",
            {
                "command": _acp_argv(),
                "env": {"PYTHONPATH": _WORKTREE_ROOT},
                "inject_corsi_mcp": False,
                "harness": "echo-v2",
            },
        )
        assert st == 200 and switched["harness"] == "echo-v2"

        # Close succeeds even if an in-flight turn left _busy=True (prevents child process leak).
        server.interactive_controller._busy = True  # noqa: SLF001
        st, closed = _call("POST", "/api/interactive/close", {})
        assert st == 200 and closed["success"] is True
        st, after = _call("GET", "/api/interactive/status")
        assert st == 200 and after["active"] is False and after["busy"] is False
    finally:
        server.shutdown()
        server.server_close()
