# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Contract tests for AcpSessionDriver multi-turn continuous sessions and fail-closed resume."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from corsi.adapters.worker.continuous_session.acp_driver import AcpSessionDriver
from corsi.adapters.worker.continuous_session.manager import TURN_IDENTITY, read_json

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[5]

_FAKE_ACP_SERVER = """
import asyncio, json, os, sys
from pathlib import Path
from corsi.substrate.acp import ACPServer

LOAD_ENABLED = sys.argv[1] == "resume"
STATE_FILE = Path(sys.argv[2])

class Backend:
    async def new_session(self, cwd, mcp_servers):
        home = Path(os.environ["HOME"])
        sid = "acp-sess-1"
        data = {"sid": sid, "home": str(home), "turns": []}
        STATE_FILE.write_text(json.dumps(data), encoding="utf-8")
        return sid

    async def load_session(self, session_id, cwd, mcp_servers):
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if session_id != data["sid"]:
            raise ValueError(f"unknown session {session_id}")
        return session_id

    async def prompt(self, session_id, text, emit_update, request_permission):
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        data["turns"].append({"sid": session_id, "text": text, "home": os.environ["HOME"]})
        STATE_FILE.write_text(json.dumps(data), encoding="utf-8")
        reply = f"TURN-{len(data['turns'])}:{session_id}"
        await emit_update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": reply}})
        return {"stopReason": "end_turn", "usage": {"input_tokens": 3, "output_tokens": 2}}

    async def cancel(self, session_id):
        return None

asyncio.run(ACPServer(Backend(), agent_capabilities={"loadSession": LOAD_ENABLED}).serve())
"""


def _make_turn(tmp_path: Path, *, sequence: int, previous_session_id: str | None, cmd: list[str]) -> dict:
    return {
        "schema": "corsi.session-operator.v1",
        "scope_id": "0123456789abcdef",
        "binding": "b" * 64,
        "backend": "jiuwenswarm",
        "attempt_id": f"attempt-{sequence}",
        "call_key": f"call-{sequence}",
        "sequence": sequence,
        "directory": str(tmp_path / "session"),
        "receipt_path": str(tmp_path / f"receipt-{sequence}.json"),
        "previous_session_id": previous_session_id,
        "model": "test-model",
        "history_policy": "best_effort",
        "driver": {
            "api_key_env": "TEST_MODEL_KEY",
            "base_url_env": "TEST_MODEL_BASE",
            "model_env": "MODEL_NAME",
            "timeout": 15,
            "max_turns": 5,
            "adapter_command": cmd,
        },
    }


def test_acp_session_driver_normalize_config_rejects_legacy_fields():
    driver = AcpSessionDriver("jiuwenswarm")
    with pytest.raises(ValueError, match="Invalid ACP session driver fields"):
        driver.normalize_config({"source_dir": "/opt/corsi-backends/jiuwenswarm"})
    normalized = driver.normalize_config({"api_key_env": "MY_KEY", "base_url_env": "MY_BASE"})
    assert set(normalized["env_names"]) == {"MODEL_NAME", "MY_BASE", "MY_KEY"}


def test_acp_session_driver_resumes_two_turns_and_isolates_home(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(_ROOT))
    state_file = tmp_path / "server-state.json"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    prompt1 = tmp_path / "p1.md"
    prompt1.write_text("first prompt", encoding="utf-8")
    prompt2 = tmp_path / "p2.md"
    prompt2.write_text("second prompt", encoding="utf-8")
    cmd = [sys.executable, "-u", "-c", _FAKE_ACP_SERVER, "resume", str(state_file)]

    driver = AcpSessionDriver("jiuwenswarm")
    t1 = _make_turn(tmp_path, sequence=1, previous_session_id=None, cmd=cmd)
    r1 = driver.run_turn(t1, workspace, prompt1, tmp_path / "state1")
    assert r1["native_session_id"] == "acp-sess-1"
    receipt1 = read_json(Path(t1["receipt_path"]))
    for key in TURN_IDENTITY:
        assert receipt1[key] == t1[key]
    assert receipt1["status"] == "completed"
    assert receipt1["safe_to_resume"] is True
    assert receipt1["resumed"] is False

    t2 = _make_turn(tmp_path, sequence=2, previous_session_id="acp-sess-1", cmd=cmd)
    r2 = driver.run_turn(t2, workspace, prompt2, tmp_path / "state2")
    assert r2["native_session_id"] == "acp-sess-1"
    assert r2["answer"] == "TURN-2:acp-sess-1"
    receipt2 = read_json(Path(t2["receipt_path"]))
    assert receipt2["status"] == "completed"
    assert receipt2["safe_to_resume"] is True
    assert receipt2["resumed"] is True
    assert receipt2["usage"] == {"input_tokens": 3, "output_tokens": 2}

    server_data = json.loads(state_file.read_text(encoding="utf-8"))
    expected_home = str((tmp_path / "session" / "home").resolve())
    assert [row["home"] for row in server_data["turns"]] == [expected_home, expected_home]


def test_acp_session_driver_fails_closed_when_peer_cannot_resume(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(_ROOT))
    state_file = tmp_path / "server-state.json"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    prompt = tmp_path / "p.md"
    prompt.write_text("second prompt", encoding="utf-8")
    cmd = [sys.executable, "-u", "-c", _FAKE_ACP_SERVER, "no-resume", str(state_file)]

    driver = AcpSessionDriver("jiuwenswarm")
    turn = _make_turn(tmp_path, sequence=2, previous_session_id="prior-session-id", cmd=cmd)
    with pytest.raises(RuntimeError, match="did not resume session"):
        driver.run_turn(turn, workspace, prompt, tmp_path / "state")
    receipt = read_json(Path(turn["receipt_path"]))
    assert receipt["status"] == "failed"
    assert receipt["safe_to_resume"] is False
    assert receipt["dispatched"] is False
