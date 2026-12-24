"""Exercise supervised stdin and cleanup with real local child processes."""

import hashlib
import os
import sys

import pytest

from corsi.substrate.process.command import run_supervised
from corsi.substrate.process.process_scope import ProcessProbe

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("data", [b"", bytes(range(256)) * 4096], ids=["default-eof", "binary-1MiB"])
def test_stdin_delivers_exact_bytes_then_eof(data):
    script = "import hashlib, sys; print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())"
    kwargs = {"data": data} if data else {}
    digest = run_supervised([sys.executable, "-c", script], timeout=10, **kwargs)
    assert digest == hashlib.sha256(data).hexdigest()


def test_child_closes_stdin_before_consuming_payload():
    script = "import os; os.close(0); print('closed')"
    assert run_supervised([sys.executable, "-c", script], data=b"x" * 2**20, timeout=10) == "closed"


def _is_live(pid):
    # The guard and child are killed together. Container PID 1 may leave a zombie.
    row = ProcessProbe().identity(pid)
    return row is not None and not row["zombie"]


def test_liveness_detects_running_process():
    assert _is_live(os.getpid())


@pytest.mark.parametrize("identity", [{"zombie": True}, None], ids=["zombie", "reaped"])
def test_liveness_excludes_exited_processes(monkeypatch, identity):
    monkeypatch.setattr(ProcessProbe, "identity", lambda self, pid: identity)
    assert _is_live(os.getpid()) is False


def test_timeout_stops_child_with_pending_stdin(tmp_path):
    pid_file = tmp_path / "started"
    script = """
import os, sys, time
from pathlib import Path
assert sys.stdin.buffer.read(1) == b'x'
Path(sys.argv[1]).write_text(str(os.getpid()))
time.sleep(30)
"""
    with pytest.raises(TimeoutError):
        run_supervised([sys.executable, "-c", script, pid_file], data=b"x" * 2**21, timeout=2)
    pid = int(pid_file.read_text())
    assert not _is_live(pid)
