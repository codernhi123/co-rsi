# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise snapshot and result boundaries for each hook transport."""

import base64
import os
from pathlib import Path
from unittest.mock import Mock

import pytest

from corsi.contracts.models import FileState
from corsi.substrate.sandbox.payload import decode_files
from corsi.substrate.sandbox.sandbox_hook import (
    SandboxHookError,
    build_sandbox_hook_request,
    run_sandbox_hook,
)


def test_hook_runs_in_separate_isolated_interpreter(monkeypatch):
    monkeypatch.setenv("CORSI_TEST_SECRET", "parent-only")
    files = {"nested/hook.py": FileState(b"""
import os
import sys
from pathlib import Path

def combine(payload):
    return [payload["n"] + int(Path("value").read_text()), os.getpid(),
            os.getenv("CORSI_TEST_SECRET"), sys.flags.isolated, sys.dont_write_bytecode]
"""), "value": b"5"}
    result = run_sandbox_hook(files, "nested/hook.py", {"n": 2}, function_name="combine")
    assert result[0] == 7
    assert result[1] != os.getpid()
    assert result[2:] == [None, 1, True]


@pytest.mark.parametrize("entrypoint", ["../hook.py", "/hook.py", "nested/../hook.py", "hook.txt"])
def test_hook_rejects_invalid_entrypoint(entrypoint):
    with pytest.raises(SandboxHookError, match=r"relative file path|\.py file"):
        run_sandbox_hook({entrypoint: b""}, entrypoint, {})


@pytest.mark.parametrize(
    "files",
    [
        {"hook.py": b"", "../unmanaged": b""},
        {"hook.py": Path("link.py")},
        {"hook.py": b"", "hook-result.json": b"0"},
    ],
)
def test_hook_rejects_unsafe_snapshot_files(files):
    with pytest.raises(SandboxHookError):
        run_sandbox_hook(files, "hook.py", {})


def test_hook_rejects_non_json_payload():
    with pytest.raises(SandboxHookError, match="JSON"):
        run_sandbox_hook({"hook.py": b""}, "hook.py", {"value": float("nan")})


@pytest.mark.parametrize("source", [
    b"def another(payload): return payload",
    b"def run(payload): raise RuntimeError('failed hook')",
    b"def run(payload): return float('inf')",
])
def test_hook_rejects_failed_process(source):
    with pytest.raises(SandboxHookError, match="exited with status"):
        run_sandbox_hook({"hook.py": source}, "hook.py", {})


def test_hook_rejects_result_symlink():
    source = b"""
from pathlib import Path
def run(payload):
    Path("hook-result.json").symlink_to("hook-input.json")
    return 1
"""
    with pytest.raises(SandboxHookError, match="regular file"):
        run_sandbox_hook({"hook.py": source}, "hook.py", {})


def test_hook_enforces_timeout():
    source = b"import time\ndef run(payload): time.sleep(5)"
    with pytest.raises(SandboxHookError, match="timed out"):
        run_sandbox_hook({"hook.py": source}, "hook.py", {}, timeout=0.2)


def test_broker_request_and_result():
    code = b"def run(payload): return payload"
    files = {"hook.py": code}
    request = build_sandbox_hook_request("run", "call", files, "hook.py", [3], image="alternate")
    assert request["image"] == "alternate"
    assert decode_files(request["files"]) == {"hook.py": code, "hook-input.json": b"[3]"}
    broker = Mock()
    broker.execute.return_value = {
        "result": {"exit_code": 0, "files": {"hook-result.json": base64.b64encode(b"[3]").decode()}},
    }
    assert run_sandbox_hook(
        files, "hook.py", [3], broker_client=broker, run_id="run", execution_id="call",
    ) == [3]
    broker.execute.assert_called_once()
    sent = broker.execute.call_args.args[0]
    assert (sent["run_id"], sent["execution_id"], sent["gateway_ref"], sent["sandbox_hook"]) == (
        "run", "call", "none", True,
    )
    assert sent["result_paths"] == ["hook-result.json"]


@pytest.mark.parametrize("result", [
    {"exit_code": 0, "files": {}},
    {"exit_code": 0, "files": {"hook-result.json": "TmFO"}},
    {"exit_code": 1, "files": {"hook-result.json": "bnVsbA=="}},
    {"exit_code": 0, "timed_out": True},
])
def test_broker_rejects_invalid_result(result):
    broker = Mock()
    broker.execute.return_value = {"result": result}
    with pytest.raises(SandboxHookError):
        run_sandbox_hook({"hook.py": b""}, "hook.py", {}, broker_client=broker)


def test_hook_rejects_local_when_disallowed_and_logs_warning(caplog):
    code = b"def run(payload): return {'ok': True}"
    with pytest.raises(SandboxHookError, match="disabled"):
        run_sandbox_hook({"hook.py": code}, "hook.py", {}, allow_local=False)
    with caplog.at_level("WARNING", logger="corsi.substrate.sandbox.sandbox_hook"):
        assert run_sandbox_hook({"hook.py": code}, "hook.py", {}) == {"ok": True}
    assert any("without OS/network isolation" in rec.message for rec in caplog.records)
