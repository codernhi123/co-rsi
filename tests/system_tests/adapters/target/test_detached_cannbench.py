"""Real detached processes, callback loss and idempotent short-query recovery."""

import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("fcntl")

from corsi.adapters.shared import remote_task
from corsi.adapters.shared.receipt_inbox import ReceiptInbox, serve
from corsi.adapters.target.cannbench import client, detached, remote_job

pytestmark = [
    pytest.mark.skipif(sys.platform != "linux", reason="Remote supervision requires Linux"),
    pytest.mark.live_env,
]


def request(tmp_path, url, script):
    return dict(
        job_id="job",
        worker=Path(remote_task.__file__).read_text(),
        supervisor=Path(remote_job.__file__).read_text(),
        timeout=20,
        callback_url=url,
        callback_token="private-token",
        execution=dict(nonce="job", script=script, cleanup_timeout=2),
    )


def submit(directory, value):
    result = subprocess.run(
        [sys.executable, str(Path(remote_task.__file__)), "submit", str(directory)],
        input=json.dumps(value),
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == 0, result.stderr


def test_duplicate_submit_and_callback_retry_never_duplicate_execution(tmp_path):
    class RetryInbox(ReceiptInbox):
        rejected = False

        def accept(self, token, raw):
            if not self.rejected:
                self.rejected = True
                raise OSError("Fixture: first durable write unavailable")
            return super().accept(token, raw)

    inbox = RetryInbox(tmp_path / "inbox", "job", "private-token")
    counter = tmp_path / "executed"
    directory = tmp_path / "remote"
    with serve(inbox) as address:
        value = request(
            tmp_path, f"http://127.0.0.1:{address[1]}/receipt", f"echo once >> {counter}; sleep .4; echo diagnostic"
        )
        submit(directory, value)
        submit(directory, value)
        end = time.monotonic() + 8
        while inbox.read() is None and time.monotonic() < end:
            time.sleep(0.05)
        receipt = inbox.read()
        assert receipt is not None and receipt["completion"]["code"] == 0
        assert detached.valid_completion(receipt["completion"], "job")
        assert counter.read_text().splitlines() == ["once"]
        assert "diagnostic" in receipt["stdout"]
        assert inbox.rejected and (directory / "result.json").exists()
        submit(directory, value)
        assert counter.read_text().splitlines() == ["once"]
        value = dict(value, execution=dict(value["execution"], script="echo wrong"))
        conflict = subprocess.run(
            [sys.executable, str(Path(remote_task.__file__)), "submit", str(directory)],
            input=json.dumps(value),
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert conflict.returncode != 0 and "Conflicting task submission" in conflict.stderr
        assert counter.read_text().splitlines() == ["once"]


@pytest.mark.parametrize("lose_ack", [False, True])
def test_dispatch_push_or_short_query_after_lost_submit_ack(tmp_path, monkeypatch, lose_ack):
    # Only transport is substituted. The task spool, supervisor, HTTP inbox and
    # actual child command all run, including launch after the SSH channel exits.
    class Route:
        def __init__(self, config, address):
            self.port = 1 if lose_ack else address[1]
            self.client = SimpleNamespace(get_transport=lambda: SimpleNamespace(is_active=lambda: True))

        def ensure(self, **kwargs):
            pass

        def close(self):
            pass

    monkeypatch.setattr(detached, "CallbackRoute", Route)
    first = True

    def binary(config, script, *, timeout, data=None):
        nonlocal first
        p = subprocess.run(["/bin/bash", "-lc", script], input=data, capture_output=True, timeout=timeout)
        if data is not None and first and lose_ack:
            from corsi.contracts.benchmark import AdapterError

            first = False
            raise AdapterError("Fixture: launch accepted but acknowledgement lost", retryable=True)
        return dict(code=p.returncode, stdout=p.stdout, stderr=p.stderr, timed_out=False)

    def text(config, script, *, timeout):
        r = binary(config, script, timeout=timeout)
        return dict(r, stdout=r["stdout"].decode(), stderr=r["stderr"].decode())

    monkeypatch.setattr(client, "_ssh_binary", binary)
    monkeypatch.setattr(client, "_ssh", text)
    evidence = []
    benchmark = SimpleNamespace(
        config={}, write_evidence=lambda name, raw: evidence.append((name, raw)) or {"path": name}
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    reports = tmp_path / "reports"
    reports.mkdir()
    counter = tmp_path / "executed"
    script = f"echo once >> {counter}; sleep 1; echo '{{\"score\":2}}' > {reports}/cann_final_eval_smoke.json"
    result = detached.dispatch(
        benchmark,
        workspace,
        dict(receipt_poll_interval=2),
        dict(nonce="job", remote_reports=str(reports)),
        script,
        timeout=25,
    )
    assert result["code"] == 0 and not result["timed_out"]
    assert result["receipt_delivery"] == ("pull-reconciliation" if lose_ack else "push")
    assert counter.read_text().splitlines() == ["once"]
    assert result["remote_report_bundle"]["sha256"]
    assert json.loads((reports / ".corsi-task-job/result.json").read_text())["completion"]["cleanup_confirmed"]


def test_detached_timeout_cleans_sets_id_descendant_and_publishes_failure(tmp_path):
    inbox = ReceiptInbox(tmp_path / "inbox", "job", "private-token")
    pid = tmp_path / "child.pid"
    directory = tmp_path / "remote"
    script = f"setsid sh -c 'echo $$ > {pid}; trap \"\" TERM; sleep 60' & wait"
    with serve(inbox) as address:
        value = request(tmp_path, f"http://127.0.0.1:{address[1]}/receipt", script)
        value["timeout"] = 0.5
        submit(directory, value)
        end = time.monotonic() + 8
        while inbox.read() is None and time.monotonic() < end:
            time.sleep(0.05)
        result = inbox.read()
        assert result is not None and result["completion"]["timed_out"]
        assert detached.valid_completion(result["completion"], "job")
        assert not Path("/proc", pid.read_text().strip()).exists()
