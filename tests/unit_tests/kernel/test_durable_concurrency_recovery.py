# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Frozen plans, full call terminals and real bounded executions."""

import pytest

from corsi.contracts.models import OpSpec
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.runtime import OrchestrationRuntime
from tests.unit_tests.kernel.durable_selection import SelectCallable, items
from tests.unit_tests.kernel.runtime_scenarios import make_kernel


def test_business_failure_is_saved_and_restored_without_revalidation(tmp_path):
    kernel, root = make_kernel(tmp_path)
    runtime = OrchestrationRuntime(kernel)
    item = items(runtime, root, tmp_path, 1)[0]

    def reject(value, item):
        raise InvalidOperatorOutput("Rejected evidence")

    with pytest.raises(InvalidOperatorOutput, match="Rejected evidence"):
        runtime.compute(
            "call",
            SelectCallable(validate=reject),
            request=item["request"],
            slot="select",
            role="select",
            config_override=item["config_override"],
        )
    rebuilt, _ = make_kernel(tmp_path)
    with pytest.raises(InvalidOperatorOutput, match="Rejected evidence"):
        OrchestrationRuntime(rebuilt).compute(
            "call",
            SelectCallable(),
            request=item["request"],
            slot="select",
            role="select",
            config_override=item["config_override"],
        )


def test_saved_stage_and_completed_terminal_reuse_one_execution(tmp_path):
    kernel, root = make_kernel(tmp_path)
    runtime = OrchestrationRuntime(kernel)
    item = items(runtime, root, tmp_path, 1)[0]
    spec = runtime.operator_spec("select")
    value = runtime.compute(
        "call",
        spec,
        request=item["request"],
        slot="select",
        role="select",
        config_override=item["config_override"],
    )
    completed, _ = make_kernel(tmp_path)
    assert completed.journal.get("call:call:terminal")["status"] == "completed"
    assert (
        OrchestrationRuntime(completed).compute(
            "call",
            spec,
            request=item["request"],
            slot="select",
            role="select",
            config_override=item["config_override"],
        )
        == value
    )
    assert (tmp_path / "ops.log").read_text().splitlines() == ["select"]


def test_process_crash_recovers_partial_batch_without_reexecuting_saved_calls(tmp_path):
    import os
    import subprocess
    import sys
    import time

    from corsi.kernel.dispatch.worker import ExecutionUncertain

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
    spec = runtime.operator_spec("select")
    specs = [
        OpSpec(
            key=f"select-{i}",
            operator=spec,
            request=inputs[i]["request"],
            slot="select",
            role="select",
            config_override=inputs[i]["config_override"],
        )
        for i in range(3)
    ]
    results = runtime.map_ops("crash-round", specs)
    assert [result.key for result in results] == ["select-0", "select-1", "select-2"]
    assert all(not result.failed for result in results)
    assert kernel.journal.get("call:select-0:terminal") == completed
    assert kernel.journal.get("select-1:execution:0") == saved_execution
    assert kernel.journal.get("select-0:start:1") is None
    assert kernel.journal.get("select-1:start:1") is None
    assert len(kernel.archive.query(kind="call_result")) == 3


def test_rollout_process_exit_during_postprocessing_reuses_completed_sample(tmp_path):
    import os
    import subprocess
    import sys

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
    assert list((kernel.archive.directory / "evaluations").glob("*")) or (tmp_path / "eval.log").exists()
    batch = runtime.rollout("rollout", root.snapshot_id, task_ids=("train", "train-2"), attempt="attempt-0")
    assert batch.report["complete"] and batch.report["evaluation_id"] == "rollout"
    assert (tmp_path / "eval.log").read_text().splitlines() == [
        "execute:train",
        "grade:train",
        "execute:train-2",
        "grade:train-2",
    ]


def test_unknown_execution_termination_blocks_replacement(tmp_path):
    import hashlib

    from corsi.kernel.dispatch.worker import ExecutionUncertain, publish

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
        runtime.compute(
            "unknown",
            runtime.operator_spec("select"),
            request=item["request"],
            slot="select",
            role="select",
            config_override=item["config_override"],
        )
    assert kernel.journal.get("unknown:start:1") is None
    assert not (tmp_path / "ops.log").exists()


def test_restart_after_fixed_deadline_does_not_refresh_or_dispatch(tmp_path):
    import os
    import subprocess
    import sys
    import time

    program = """
import os, sys
from pathlib import Path
from tests.unit_tests.kernel.runtime_scenarios import make_kernel
from tests.unit_tests.kernel.durable_selection import items
from corsi.orchestration.runtime import OrchestrationRuntime
kernel, root = make_kernel(Path(sys.argv[1]), stage_timeout=.15, crash="select:started")
runtime = OrchestrationRuntime(kernel)
item = items(runtime, root, Path(sys.argv[1]), 1)[0]
runtime.compute(
    "deadline",
    runtime.operator_spec("select"),
    request=item["request"],
    slot="select",
    role="select",
    config_override=item["config_override"],
)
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
    with pytest.raises(TimeoutError):
        runtime.compute(
            "deadline",
            runtime.operator_spec("select"),
            request=item["request"],
            slot="select",
            role="select",
            config_override=item["config_override"],
        )
    assert kernel.journal.get("deadline:deadline") == original
    assert kernel.journal.get("deadline:start:1") is None
    assert not (tmp_path / "ops.log").exists()


def test_evaluate_retry_blocks_terminal_flags_and_recognizes_timed_out(tmp_path):
    from corsi.orchestration.subprocess_exec import _evaluate_retry

    kernel, _root = make_kernel(tmp_path)
    spec = {"retry_safe": True}
    should_retry, reason, excluded = _evaluate_retry(
        kernel,
        {"status": "timed_out", "retryable": True},
        spec,
        slot="optimize",
        role="optimize",
        ordinal=0,
        max_ordinal=3,
        stage_deadline=None,
    )
    assert (should_retry, reason, excluded) == (False, "timeout", True)


@pytest.mark.parametrize("flag", ["fatal", "cancelled", "budget_exhausted"])
def test_evaluate_retry_blocks_terminal_flag(tmp_path, flag):
    from corsi.orchestration.subprocess_exec import _evaluate_retry

    kernel, _root = make_kernel(tmp_path)
    should_retry, reason, excluded = _evaluate_retry(
        kernel,
        {"status": "failed", flag: True, "retryable": True, "execution": {"termination_reason": "scheduler_exited"}},
        {"retry_safe": True},
        slot="optimize",
        role="optimize",
        ordinal=0,
        max_ordinal=3,
        stage_deadline=None,
    )
    assert (should_retry, reason, excluded) == (False, "terminal_flag", True)


def test_completed_edit_resume_without_workspace_raises_uncertain(tmp_path):
    from corsi.contracts.models import DiagnosisReport, OperatorContext
    from corsi.kernel.dispatch.worker import ExecutionUncertain
    from corsi.orchestration.subprocess_exec import _save_execution, execute_edit_subprocess_steps
    from corsi.substrate.storage.scope_guard import ScopeGuard

    kernel, root = make_kernel(tmp_path)
    _save_execution(kernel, "lost-ws:opt", 0, {"status": "completed", "result": {"summary": "done"}}, "edit")
    gen = execute_edit_subprocess_steps(
        kernel,
        "lost-ws:opt",
        {"module": "tests.unit_tests.kernel.runtime_scenarios", "name": "Operators", "config": {}},
        parent_snap=root,
        effective_scope=ScopeGuard(kernel.scope.spec),
        workspace_policy={},
        request=DiagnosisReport(root.snapshot_id, "edit"),
        ctx=OperatorContext(call_id="lost-ws:opt"),
        slot="optimize",
        timeout_s=5.0,
        validate_fn=lambda r: r,
    )
    with pytest.raises(ExecutionUncertain, match="workspace is unavailable"):
        next(gen)
