# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Managed deadlines exclude caller bookkeeping but reject late method results."""

import hashlib
import json

import pytest

from corsi.kernel.dispatch.worker import ProcessExecutor
from corsi.kernel.evaluation.managed import ManagedEvaluation
from tests.support.benchmark import evaluation_prepared
from tests.support.evaluation import Benchmark as BaseBenchmark
from tests.support.evaluation import run, setup
from tests.unit_tests.kernel.runtime_scenarios import spec


def test_managed_evaluation_does_not_reapply_deadline_after_bookkeeping(tmp_path):
    evaluator, _, _, _ = setup()
    evaluator.tasks = evaluator.tasks[:1]
    now = [0.0]

    def clock():
        return now[0]

    evaluator.clock = clock
    executor = ProcessExecutor(tmp_path / "executions")
    original = executor.execute

    def execute(*args, **kwargs):
        result = original(*args, **kwargs)
        # Simulate delayed receipt/ledger processing after a positively ended call.
        now[0] += 20
        return result

    executor.execute = execute
    evaluator.call_runner = ManagedEvaluation(
        executor,
        dict(module="tests.support.evaluation", name="Target"),
        dict(
            module="tests.support.evaluation",
            name="Benchmark",
            prepared=evaluation_prepared(BaseBenchmark, evaluator.tasks),
            runtime=dict(directory=str(tmp_path), run_id="run", root_id="snapshot"),
        ),
    )
    report = run(evaluator, execution_timeout=5, grading_timeout=5)
    assert report["valid"] == 1 and report["errors"] == 0
    assert all(call["elapsed"] >= 20 and call["error"] is None for call in report["items"][0]["calls"])


def test_unmanaged_evaluation_keeps_wall_time_limit():
    evaluator, target, _, _ = setup()
    now = [0.0]

    def clock():
        return now[0]

    evaluator.clock = clock
    original = target.execute

    def execute(*args, **kwargs):
        now[0] += 20
        return original(*args, **kwargs)

    target.execute = execute
    report = run(evaluator)
    assert report["errors"] == 1 and report["not_started"] == 9
    assert report["items"][0]["reason"] == "Adapter exceeded its time limit"


@pytest.mark.parametrize("late", [False, True])
def test_recovery_uses_method_return_not_cleanup_timestamp(tmp_path, late):
    executor = ProcessExecutor(tmp_path / "executions")
    initial = executor.execute(
        "boundary",
        spec("Operators", tmp_path / "pids"),
        "background",
        [],
        timeout=5,
        kwargs={"delay": 0},
    )
    assert initial["status"] == "completed"
    directory = executor.directory / hashlib.sha256(b"boundary").hexdigest()
    request = json.loads((directory / "request.json").read_text())
    worker = json.loads((directory / "result.json").read_text())
    request["deadline"] = worker["ended_at"] + (-0.1 if late else 0.1)
    (directory / "request.json").write_text(json.dumps(request))
    finished = json.loads((directory / "finished.json").read_text())
    finished["ended_at"] = worker["ended_at"] + 5
    (directory / "finished.json").write_text(json.dumps(finished))
    before = (directory / "result.json").read_bytes()
    recovered = executor.recover("boundary")
    assert recovered["status"] == ("failed" if late else "completed")
    if late:
        assert recovered["fatal"] and recovered["retryable"] is False
    assert executor.recover("boundary") == recovered
    assert (directory / "result.json").read_bytes() == before


def test_real_grade_timeout_remains_fatal(tmp_path):
    executor = ProcessExecutor(tmp_path / "executions")
    result = executor.execute(
        "grade-timeout",
        dict(
            module=__name__,
            name="SlowBenchmark",
            prepared=evaluation_prepared(SlowBenchmark, ()),
            runtime=dict(directory=str(tmp_path), run_id="run", root_id="snapshot"),
        ),
        "grade",
        [None, {}],
        timeout=1,
        kwargs={"timeout": 1},
    )
    assert result["status"] == "failed" and result["fatal"]
    assert result["execution"]["termination_reason"] == "timeout"
    assert result["retryable"] is False


def test_current_execution_cannot_use_legacy_deadline_exception(current_execution_copy):
    from corsi.kernel.dispatch.worker import ExecutionUncertain

    executor, directory = current_execution_copy
    path = directory / "request.json"
    original = path.read_text()
    before = (directory / "result.json").read_bytes()
    for deadline in ("missing", None, True, float("nan")):
        request = json.loads(original)
        if deadline == "missing":
            del request["deadline"]
        else:
            request["deadline"] = deadline
        path.write_text(json.dumps(request))
        with pytest.raises(ExecutionUncertain, match="deadline"):
            executor.recover("current")
        assert (directory / "result.json").read_bytes() == before


class SlowBenchmark(BaseBenchmark):
    def grade(self, task, output, *, timeout):
        import time

        time.sleep(60)
        return super().grade(task, output, timeout=timeout)
