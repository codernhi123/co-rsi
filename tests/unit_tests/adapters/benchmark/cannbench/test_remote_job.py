# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Remote completion includes escaped descendants, not merely the SSH exit."""

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from corsi.adapters.target.cannbench import remote_job
from corsi.contracts.benchmark import AdapterError


@pytest.mark.skipif(sys.platform != "linux", reason="Verifier ownership uses Linux subreaping")
@pytest.mark.parametrize("timeout", [False, True])
def test_remote_supervisor_ends_setsid_descendant_before_completion(tmp_path, timeout):
    child_pid = tmp_path / "child.pid"
    program = (
        "import subprocess,sys,time; "
        'p=subprocess.Popen([sys.executable,"-c",'
        '"import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); time.sleep(60)"],'
        "start_new_session=True); "
        f'open({str(child_pid)!r},"w").write(str(p.pid)); ' + ("time.sleep(60)" if timeout else "time.sleep(.2)")
    )
    receipt = tmp_path / "receipt.json"
    request = dict(
        script=shlex.join([sys.executable, "-c", program]),
        receipt=str(receipt),
        nonce="owned-test",
        timeout=0.6,
        cleanup_timeout=2,
    )
    try:
        result = subprocess.run(
            [sys.executable, remote_job.__file__, json.dumps(request)], capture_output=True, timeout=8
        )
        proof = json.loads(receipt.read_text())
        assert proof["cleanup_confirmed"] and proof["remaining_pids"] == []
        assert proof["timed_out"] is timeout
        assert result.returncode == (124 if timeout else 0)
        # PID existence, not the supervisor's own assertion, proves cleanup.
        assert not Path("/proc", child_pid.read_text()).exists()
    finally:
        if child_pid.exists():
            try:
                os.kill(int(child_pid.read_text()), 9)
            except ProcessLookupError:
                pass


def test_probe_preserves_uncertain_job_identity_before_private_workspace_disappears(tmp_path):
    from corsi.adapters.benchmark.cannbench.operator_probe import OperatorProbeService

    (tmp_path / "dispatch.json").write_text(json.dumps(dict(attempt_id="owned-job", remote_reports="/owned/reports")))
    (tmp_path / "execution.json").write_text(json.dumps(dict(code=-1, timed_out=True, stdout="private logs")))
    (tmp_path / "status.json").write_text(
        json.dumps(
            dict(status="uncertain", dispatch=dict(path="dispatch.json"), execution_log=dict(path="execution.json"))
        )
    )
    records = {}
    service = OperatorProbeService.__new__(OperatorProbeService)
    service.benchmark = SimpleNamespace(directory=tmp_path, config={"eval": {}})
    service.ctx = SimpleNamespace(record=lambda name, value: records.update({name: value}))
    service._failure_log(
        AdapterError(
            "unconfirmed", facts={"remote_execution": dict(status="uncertain", evidence=dict(path="status.json"))}
        ),
        "platform",
    )
    saved = records["cannbot-remote-execution-uncertain"]
    assert service.remote_uncertain
    assert saved["dispatch"]["attempt_id"] == "owned-job"
    assert saved["execution_log"] == dict(code=-1, timed_out=True)
