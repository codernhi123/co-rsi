# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for isolated operator subprocess execution."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

from corsi.substrate.process.command import run_operator_in_subprocess

pytestmark = pytest.mark.unit


def _pid_is_live(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    stat_path = Path(f"/proc/{pid}/stat")
    if stat_path.is_file():
        try:
            raw = stat_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return False
        after_comm = raw.rsplit(")", 1)[-1].lstrip()
        if after_comm.startswith("Z"):
            return False
    return True


def test_run_operator_in_subprocess_strips_secrets_injection_and_disables_hooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod_name = "isolated_test_operator_mod_x9"
    mod_path = tmp_path / f"{mod_name}.py"
    mod_path.write_text(
        "import os\n"
        "def run(payload):\n"
        "    return {\n"
        "        'echo': payload['value'],\n"
        "        'has_key': 'OPENAI_API_KEY' in os.environ,\n"
        "        'has_token': 'GITHUB_TOKEN' in os.environ,\n"
        "        'has_ld_preload': 'LD_PRELOAD' in os.environ,\n"
        "        'has_dyld': 'DYLD_INSERT_LIBRARIES' in os.environ,\n"
        "        'corsi_hooks': os.environ.get('CORSI_DISABLE_LOCAL_HOOKS'),\n"
        "        'claude_hooks': os.environ.get('CLAUDE_DISABLE_PROJECT_HOOKS'),\n"
        "        'codex_config': os.environ.get('CODEX_DISABLE_PROJECT_CONFIG'),\n"
        "        'allowed_var': os.environ.get('CORSI_ALLOWED_OPT', ''),\n"
        "        'extra': os.environ.get('CORSI_EXTRA_TEST', ''),\n"
        "    }\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENAI_API_KEY", "sk-parent-secret-must-not-leak")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp-parent-token-must-not-leak")
    monkeypatch.setenv("LD_PRELOAD", "/tmp/evil.so")
    monkeypatch.setenv("DYLD_INSERT_LIBRARIES", "/tmp/evil.dylib")
    monkeypatch.setenv("CORSI_DISABLE_LOCAL_HOOKS", "0")
    monkeypatch.setenv("CORSI_ALLOWED_OPT", "safe-value")
    assert mod_name not in sys.modules

    result = run_operator_in_subprocess(
        mod_name,
        "run",
        {"value": 42},
        timeout_sec=10.0,
        pythonpath=[str(tmp_path)],
        extra_env={"CORSI_EXTRA_TEST": "visible"},
        extra_allowlist=("CORSI_ALLOWED_OPT", "OPENAI_API_KEY", "LD_PRELOAD"),
    )

    assert result == {
        "echo": 42,
        "has_key": False,
        "has_token": False,
        "has_ld_preload": False,
        "has_dyld": False,
        "corsi_hooks": "1",
        "claude_hooks": None,
        "codex_config": None,
        "allowed_var": "safe-value",
        "extra": "visible",
    }
    assert mod_name not in sys.modules


def test_run_operator_in_subprocess_kills_hanging_process_group_on_timeout(tmp_path: Path) -> None:
    mod_name = "hanging_test_operator_mod_x9"
    pid_file = tmp_path / "child.pid"
    mod_path = tmp_path / f"{mod_name}.py"
    mod_path.write_text(
        "import pathlib, subprocess, sys, time\n"
        "def hang(payload):\n"
        "    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "    pathlib.Path(payload['pid_file']).write_text(str(child.pid), encoding='utf-8')\n"
        "    time.sleep(30)\n"
        "    return {'ok': True}\n",
        encoding="utf-8",
    )

    with pytest.raises(TimeoutError, match="timed out"):
        run_operator_in_subprocess(
            mod_name,
            "hang",
            {"pid_file": str(pid_file)},
            timeout_sec=0.3,
            pythonpath=[str(tmp_path)],
        )

    assert mod_name not in sys.modules
    if pid_file.exists():
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())
        # Give OS a moment to reap SIGKILLed process group member; ignore unreaped Linux container zombies.
        for _ in range(40):
            if not _pid_is_live(child_pid):
                break
            time.sleep(0.025)
        assert not _pid_is_live(child_pid)


def test_run_operator_in_subprocess_reports_failure_and_invalid_return_type(tmp_path: Path) -> None:
    mod_name = "error_test_operator_mod_x9"
    mod_path = tmp_path / f"{mod_name}.py"
    mod_path.write_text(
        "import sys\n"
        "def fail(payload):\n"
        "    sys.stderr.write('boom-detail\\n')\n"
        "    sys.exit(3)\n"
        "def bad_type(payload):\n"
        "    return ['not', 'a', 'dict']\n",
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match="exit code 3: boom-detail"):
        run_operator_in_subprocess(mod_name, "fail", {}, pythonpath=[str(tmp_path)])

    with pytest.raises(ValueError, match="must return a JSON object, got list"):
        run_operator_in_subprocess(mod_name, "bad_type", {}, pythonpath=[str(tmp_path)])
    assert mod_name not in sys.modules
