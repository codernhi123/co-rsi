# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Frozen plans, full call terminals and real bounded executions."""

import pytest

from corsi.contracts.models import OperatorContext
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.runtime import OrchestrationRuntime
from tests.unit_tests.kernel.durable_selection import items, select_operator
from tests.unit_tests.kernel.runtime_scenarios import make_kernel


def test_business_failure_is_saved_and_restored_without_revalidation(tmp_path):
    kernel, root = make_kernel(tmp_path)
    runtime = OrchestrationRuntime(kernel)
    item = items(runtime, root, tmp_path, 1)[0]

    def reject(value, item):
        raise InvalidOperatorOutput("Rejected evidence")

    with pytest.raises(InvalidOperatorOutput, match="Rejected evidence"):
        runtime.call(select_operator(validate=reject), stage_input=item, key="call")
    rebuilt, _ = make_kernel(tmp_path)
    with pytest.raises(InvalidOperatorOutput, match="Rejected evidence"):
        OrchestrationRuntime(rebuilt).call(select_operator(), stage_input=item, key="call")
    assert (tmp_path / "ops.log").read_text().splitlines() == ["select"]


def test_saved_stage_and_completed_terminal_reuse_one_execution(tmp_path):
    kernel, root = make_kernel(tmp_path)
    runtime = OrchestrationRuntime(kernel)
    item = items(runtime, root, tmp_path, 1)[0]

    def interrupt(value, item, key):
        raise KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt):
        runtime.call(select_operator(interrupt), stage_input=item, key="call")
    assert kernel.journal.get("call:call:terminal") is None
    rebuilt, _ = make_kernel(tmp_path)
    value = OrchestrationRuntime(rebuilt).call(
        select_operator(lambda v, i, k: dict(parent=v.parent_id)), stage_input=item, key="call"
    )
    assert value == dict(parent=root.snapshot_id)
    completed, _ = make_kernel(tmp_path)
    assert completed.journal.get("call:call:terminal")["status"] == "completed"

    def unexpected_completion(*args):
        pytest.fail("A saved terminal must bypass postprocessing")

    assert (
        OrchestrationRuntime(completed).call(select_operator(unexpected_completion), stage_input=item, key="call")
        == value
    )
    assert (tmp_path / "ops.log").read_text().splitlines() == ["select"]


def test_process_crash_recovers_partial_batch_without_reexecuting_saved_calls(tmp_path):
    import os
    import subprocess
    import sys
    import time

    from corsi.kernel.execution.supervisor import ExecutionUncertain

    process = subprocess.run(
        [sys.executable, "-m", "tests.unit_tests.kernel.concurrency_controls", str(tmp_path)],
        env=dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path)),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert process.returncode == 79, process.stderr
    kernel, root = make_kernel(
        tmp_path, scheduling=dict(quotas=dict(search=dict(frontier=3), compute=dict(slots=3)))
    )
    kernel.operators["select"] = dict(
        module="tests.unit_tests.kernel.concurrency_controls", name="CrashSelect", retry_safe=True
    )
    until = time.monotonic() + 30
    while True:
        try:
            kernel.executor.reconcile()
            break
        except ExecutionUncertain:
            if time.monotonic() > until:
                raise
            time.sleep(0.05)
    completed = kernel.journal.get("call:select-0:terminal")
    saved_execution = kernel.journal.get("select-1:execution:0")
    assert completed["status"] == "completed" and saved_execution is not None
    assert kernel.journal.get("call:select-2:terminal") is None
    runtime = OrchestrationRuntime(kernel)
    inputs = items(runtime, root, tmp_path)
    results = runtime.map(
        select_operator(),
        inputs=inputs,
        keys=[f"select-{i}" for i in range(3)],
        batch_key="crash-round",
    )
    assert [result.key for result in results] == ["select-0", "select-1", "select-2"]
    assert all(not result.failed for result in results)
    assert kernel.journal.get("call:select-0:terminal") == completed
    assert kernel.journal.get("select-1:execution:0") == saved_execution
    assert kernel.journal.get("select-0:start:1") is None
    assert kernel.journal.get("select-1:start:1") is None
    assert kernel.journal.get("select-2:start:1") is not None
    assert len(kernel.archive.query(kind="call_result")) == 3


def test_rollout_process_exit_during_postprocessing_reuses_completed_sample(tmp_path):
    import os
    import subprocess
    import sys

    from corsi.contracts.models import TrainTask
    from tests.unit_tests.kernel.concurrency_controls import rollout_kernel

    process = subprocess.run(
        [sys.executable, "-m", "tests.unit_tests.kernel.concurrency_controls", str(tmp_path), "rollout"],
        env=dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path)),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert process.returncode == 78, process.stderr
    kernel, root = rollout_kernel(tmp_path)
    runtime = OrchestrationRuntime(kernel)
    assert kernel.journal.get("rollout") is not None
    assert kernel.journal.get("call:rollout:terminal") is None
    result = runtime.call(
        runtime.operators.rollout,
        key="rollout",
        stage_input=dict(
            attempt="attempt-0",
            parent=root.snapshot_id,
            ctx=OperatorContext(call_id="attempt-0"),
            cached=(),
            tasks=(TrainTask("train", "Observe"), TrainTask("train-2", "Observe")),
        ),
    )
    assert result["complete"] and result["evaluation_id"] == "rollout:train"
    assert (tmp_path / "ops.log").read_text().splitlines() == ["rollout"]
    assert (tmp_path / "eval.log").read_text().splitlines() == [
        "execute:train",
        "grade:train",
        "execute:train-2",
        "grade:train-2",
    ]
    assert len(kernel.archive.query(kind="call_result")) == 1


def test_unknown_execution_termination_blocks_replacement(tmp_path):
    import hashlib

    from corsi.kernel.execution.supervisor import ExecutionUncertain, publish

    kernel, root = make_kernel(tmp_path)
    runtime = OrchestrationRuntime(kernel)
    item = items(runtime, root, tmp_path, 1)[0]
    execution_id = "run:unknown:0"
    directory = kernel.executor.directory / hashlib.sha256(execution_id.encode()).hexdigest()
    directory.mkdir()
    publish(directory / "request.json", dict(execution_id=execution_id))
    kernel.journal.put(
        "unknown:start:0",
        dict(execution_id=execution_id, ordinal=0, args=[], workspace=None, started_at=1),
    )
    with pytest.raises(ExecutionUncertain):
        runtime.call(select_operator(), stage_input=item, key="unknown")
    assert kernel.journal.get("unknown:start:1") is None
    assert not (tmp_path / "ops.log").exists()


def test_restart_after_fixed_deadline_does_not_refresh_or_dispatch(tmp_path):
    import os
    import subprocess
    import sys
    import time

    from corsi.kernel.execution.supervisor import ExecutionFailed

    program = """
import os, sys
from pathlib import Path
from tests.unit_tests.kernel.runtime_scenarios import make_kernel
from tests.unit_tests.kernel.durable_selection import items, select_operator
from corsi.orchestration.runtime import OrchestrationRuntime
kernel, root = make_kernel(Path(sys.argv[1]), stage_timeout=.15, crash="select:started")
runtime = OrchestrationRuntime(kernel)
item = items(runtime, root, Path(sys.argv[1]), 1)[0]
runtime.call(select_operator(), stage_input=item, key="deadline")
"""
    result = subprocess.run(
        [sys.executable, "-c", program, str(tmp_path)],
        env=dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path)),
        timeout=30,
    )
    assert result.returncode == 77
    kernel, root = make_kernel(tmp_path, stage_timeout=0.15)
    original = kernel.journal.get("deadline:deadline")
    time.sleep(max(0, original["deadline"] - time.time()) + 0.02)
    runtime = OrchestrationRuntime(kernel)
    item = items(runtime, root, tmp_path, 1)[0]
    with pytest.raises(ExecutionFailed):
        runtime.call(select_operator(), stage_input=item, key="deadline")
    assert kernel.journal.get("deadline:deadline") == original
    assert kernel.journal.get("deadline:start:1") is None
    assert not (tmp_path / "ops.log").exists()
