# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Persistent six-stage execution and recovery after real process crashes."""

import hashlib
import json
import os
import subprocess
import sys
import time

import pytest

from corsi.contracts.benchmark import AdapterError, Task
from corsi.kernel.assembly import PreparedRun
from corsi.kernel.dispatch.worker import ExecutionUncertain
from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder
from tests.unit_tests.kernel.runtime_scenarios import Target, make_kernel

pytestmark = pytest.mark.replay_e2e


def launch(directory, **options):
    return subprocess.Popen(
        [sys.executable, "-m", "tests.unit_tests.kernel.runtime_scenarios", str(directory), json.dumps(options)],
        env=dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path)),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def wait_for(predicate, timeout=10):
    until = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= until:
            pytest.fail("Timed out waiting for process evidence")
        time.sleep(0.02)


@pytest.mark.parametrize(
    "point",
    [
        "diagnose:started",
        "diagnose:committed",
    ],
)
def test_crash_boundaries_resume_without_repeating_results(tmp_path, point):
    process = launch(tmp_path, crash=point)
    stdout, stderr = process.communicate(timeout=25)
    assert process.returncode == 77, (stdout, stderr)
    kernel, root = make_kernel(tmp_path)
    result = kernel.run(root)
    assert len(result["versions"]) == 2
    calls = (tmp_path / "ops.log").read_text().splitlines()
    for stage in ("select", "rollout", "diagnose", "optimize", "filter", "gate"):  # test-lint: allow-loop (checks one run's stages)
        assert calls.count(stage) == 1
    starts = [r for r in kernel.archive.history() if r["event"]["kind"] == "attempt_started"]
    assert len(starts) == 1
    assert len(kernel.archive.query(attempt_id="attempt-0", kind="call_result")) == 6
    if point == "diagnose:started":
        assert kernel.journal.get("attempt-0:diagnose:start:1") is not None


def test_scheduler_death_resumes_stage_publication_then_promotion(tmp_path):
    calls = tmp_path / "ops.log"
    saved = {}
    for point, calls_so_far in (  # test-lint: allow-loop (sequential crash-resume state chain on one run dir)
        ("diagnose:result", ["select", "rollout", "diagnose"]),
        ("diagnose:saved", ["select", "rollout", "diagnose"]),
        ("optimize:result", ["select", "rollout", "diagnose", "optimize"]),
        ("optimize:saved", ["select", "rollout", "diagnose", "optimize"]),
        ("promotion:committed", ["select", "rollout", "diagnose", "optimize", "filter", "gate"]),
    ):
        process = launch(tmp_path, crash=point)
        stdout, stderr = process.communicate(timeout=25)
        assert process.returncode == 77, (point, stdout, stderr)
        kernel, root = make_kernel(tmp_path)
        journal, archive = kernel.journal, kernel.archive
        assert {key: journal.get(key) for key in saved} == saved
        assert calls.read_text().splitlines() == calls_so_far
        assert journal.get("run:finished") is None

        stage, boundary = point.split(":")
        if stage == "promotion":
            terminal = archive.get("attempt-0:terminal")
            assert terminal["event"]["status"] == "promoted"
            continue

        key = f"attempt-0:{stage}"
        execution = f"{key}:execution:0"
        assert journal.get(execution)["status"] == "completed"
        assert archive.get(f"{key}:call-result") is None
        if boundary == "result":
            assert journal.get(key) is None
        else:
            saved[key] = journal.get(key)
            assert saved[key] is not None
        saved[execution] = journal.get(execution)

    kernel, root = make_kernel(tmp_path)
    before = calls.read_bytes()
    result = kernel.run(root)
    assert result["versions"] == [root.snapshot_id, terminal["event"]["candidate"]["snapshot_id"]]
    assert kernel.archive.get("attempt-0:terminal") == terminal
    assert len(kernel.archive.query(kind="attempt_started")) == 1
    assert len(kernel.archive.query(attempt_id="attempt-0", kind="call_result")) == 6
    assert calls.read_bytes() == before


@pytest.mark.usefixtures("direct_evaluation")
def test_rollout_reuse_preserves_original_ownership(tmp_path):
    kernel, root = make_kernel(tmp_path, mode="reuse", max_attempts=2)
    kernel.run(root)
    assert (tmp_path / "eval.log").read_text().count("execute:train") == 1
    assert kernel.journal.get("attempt-1:rollout-reference")["evaluation_id"] == "attempt-0:train"
    assert kernel.archive.evaluation("attempt-0:train")["event"]["attempt_id"] == "attempt-0"


def test_run_lock_and_scheduler_death_use_fresh_mutation_workspace(tmp_path):
    process = launch(tmp_path, mode="interrupt_optimize")
    try:
        wait_for((tmp_path / "ops.log.ready").exists, timeout=45)
        kernel, root = make_kernel(tmp_path, mode="interrupt_optimize")
        assert kernel.run(root)["status"] == "running"
        process.kill()
        process.communicate(timeout=5)

        def stopped():
            try:
                return kernel.executor.recover("run:attempt-0:optimize:0") is not None
            except ExecutionUncertain:
                return False

        wait_for(stopped)
        result = kernel.run(root)
        assert len(result["versions"]) == 2
        assert (tmp_path / "ops.log").read_text().count("optimize") == 2
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=5)


def test_actual_process_death_resumes_evaluation(tmp_path):
    run_dir = tmp_path / "run"
    evaluation_key = hashlib.sha256(repr(("run", "baseline")).encode()).hexdigest()
    directory = run_dir / "evaluations" / evaluation_key
    log = tmp_path / "eval.log"

    def facts():
        return [path.read_bytes() for path in sorted(directory.glob("*.json"), key=lambda p: int(p.stem))]

    saved = []
    for boundary, target_calls in (  # test-lint: allow-loop (sequential eval crash-resume chain accumulating facts)
        ("call", ["execute:val"]),
        ("item", ["execute:val", "grade:val"]),
        ("report", ["execute:val", "grade:val"]),
    ):
        process = launch(tmp_path, eval_crash=boundary)
        stdout, stderr = process.communicate(timeout=10)
        assert process.returncode == 78, (boundary, stdout, stderr)
        current = facts()
        assert current[: len(saved)] == saved
        assert json.loads(current[-1])["kind"] == boundary
        assert log.read_text().splitlines() == target_calls
        kernel, _ = make_kernel(tmp_path)
        assert kernel.archive.evaluation("baseline") is None
        saved = current

    kernel, root = make_kernel(tmp_path)
    assert len(kernel.run(root)["versions"]) == 2
    assert kernel.archive.evaluation("baseline") is not None
    assert facts() == saved
    calls = log.read_text()
    assert calls.count("execute:val") == 3 and calls.count("grade:val") == 3


def test_restart_does_not_reset_stage_allowance(tmp_path):
    for _ in range(3):
        process = launch(tmp_path, crash="diagnose:started")
        stdout, stderr = process.communicate(timeout=10)
        assert process.returncode == 77, (stdout, stderr)
    kernel, root = make_kernel(tmp_path)
    assert kernel.run(root)["versions"] == [root.snapshot_id]
    assert "diagnose" not in (tmp_path / "ops.log").read_text()
    assert kernel.archive.get("attempt-0:terminal")["event"]["stage"] == "diagnose"


def test_run_deadline_includes_downtime_and_preserves_baseline(tmp_path, monkeypatch):
    process = launch(tmp_path, crash="select:started", total_timeout=30)
    stdout, stderr = process.communicate(timeout=40)
    assert process.returncode == 77, (stdout, stderr)
    kernel, root = make_kernel(tmp_path, total_timeout=30)
    deadline = kernel.journal.get("run")["deadline"]
    from types import SimpleNamespace

    from corsi.kernel import runtime

    # The scheduler really died; advance only its wall clock to model downtime.
    monkeypatch.setattr(runtime, "time", SimpleNamespace(time=lambda: deadline + 0.05))
    result = kernel.run(root)
    assert result["reason"] == "deadline" and result["versions"] == [root.snapshot_id]
    assert not (tmp_path / "ops.log").exists()
    assert kernel.journal.get("run")["deadline"] == deadline
    assert kernel.audit(root.snapshot_id)["complete"]
    assert kernel.journal.get("run:finished")["reason"] == "deadline"


@pytest.mark.usefixtures("direct_evaluation")
def test_stage_index_write_failure_resumes_without_reexecution(tmp_path, monkeypatch):
    saved = None
    for committed in (False, True):  # test-lint: allow-loop (sequential uncommitted then committed failure resume)
        kernel, root = make_kernel(tmp_path)
        append = kernel.archive.append

        def fail(event, *, committed=committed, append=append):
            if event["kind"] == "call_result" and (event.get("metadata") or {}).get("stage") == "optimize":
                if committed:
                    append(event)
                raise OSError("stage index unavailable")
            return append(event)

        with monkeypatch.context() as patch:
            patch.setattr(kernel.archive, "append", fail)
            with pytest.raises(OSError, match="stage index"):
                kernel.run(root)
        result = kernel.journal.get("attempt-0:optimize")
        assert result is not None
        if committed:
            assert result == saved
        saved = result
        assert [
            r
            for r in kernel.archive.query(attempt_id="attempt-0", kind="call_result")
            if (r["event"].get("metadata") or {}).get("stage") == "filter"
        ] == []
        assert (
            len(
                [
                    r
                    for r in kernel.archive.query(attempt_id="attempt-0", kind="call_result")
                    if (r["event"].get("metadata") or {}).get("stage") == "optimize"
                ]
            )
            == int(committed)
        )
        assert (tmp_path / "ops.log").read_text().splitlines().count("optimize") == 1

    kernel, root = make_kernel(tmp_path)
    assert len(kernel.run(root)["versions"]) == 2
    assert kernel.journal.get("attempt-0:optimize") == saved
    assert (
        len(
            [
                r
                for r in kernel.archive.query(attempt_id="attempt-0", kind="call_result")
                if (r["event"].get("metadata") or {}).get("stage") == "optimize"
            ]
        )
        == 1
    )
    assert (tmp_path / "ops.log").read_text().splitlines().count("optimize") == 1


def test_restart_restores_all_known_usage_before_new_work(tmp_path):
    process = launch(tmp_path, crash="select:committed", token_limit=7)
    stdout, stderr = process.communicate(timeout=10)
    assert process.returncode == 77, (stdout, stderr)
    kernel, root = make_kernel(tmp_path, token_limit=7)
    result = kernel.run(root)
    assert result["reason"] == "budget_exhausted" and result["usage"]["known_tokens"] == 10
    assert result["versions"] == [root.snapshot_id]
    assert (tmp_path / "eval.log").read_text().count("execute:") == 2
    assert "optimize" not in (tmp_path / "ops.log").read_text()
    assert kernel.run(root)["usage"] == result["usage"]


def test_logical_stage_deadline_survives_scheduler_crash(tmp_path, monkeypatch):
    options = dict(stage_overrides={"diagnose": {"timeout": 3}})
    process = launch(tmp_path, crash="diagnose:started", **options)
    stdout, stderr = process.communicate(timeout=25)
    assert process.returncode == 77, (stdout, stderr)
    kernel, root = make_kernel(tmp_path, **options)
    timing = kernel.journal.get("attempt-0:diagnose:deadline")
    from types import SimpleNamespace

    from corsi.kernel import runtime

    monkeypatch.setattr(runtime, "time", SimpleNamespace(time=lambda: timing["deadline"] + 0.05))
    result = kernel.run(root)
    assert result["versions"] == [root.snapshot_id]
    assert kernel.journal.get("attempt-0:diagnose:deadline") == timing
    assert kernel.journal.get("attempt-0:diagnose:start:1") is None
    assert "diagnose" not in (tmp_path / "ops.log").read_text()


@pytest.mark.usefixtures("direct_evaluation")
def test_recover_incomplete_test_audit_only_evaluates_missing_items(tmp_path, monkeypatch):
    kernel, root = make_kernel(tmp_path, primary_metric="score")
    kernel.tasks += tuple(Task(t, t, "test", {"input": t}) for t in ("test-2", "test-3"))
    result = kernel.run(root)
    selected = result["selected_version"]
    evaluation_log = tmp_path / "eval.log"
    execute = Target.execute
    failing = True

    def target(self, snapshot_id, task, *, timeout):
        if task.task_id == "test-2" and failing:
            raise AdapterError("Target unavailable", fatal=True)
        response = execute(self, snapshot_id, task, timeout=timeout)
        response["token_usage"]["complete"] = True
        return response

    monkeypatch.setattr(Target, "requires_usage", True, raising=False)
    monkeypatch.setattr(Target, "execute", target)
    with pytest.raises(RuntimeError, match="facility failed: test-audit"):
        kernel.audit(selected)
    source = kernel.archive.evaluation("test-audit")
    source_report = EvaluationRecorder(kernel.archive).load("test-audit")[-1]["report"]
    assert [item["status"] for item in source_report["items"]] == ["graded", "error", "not_started"]
    with pytest.raises(ValueError, match="distinct evaluation IDs"):
        kernel.audit(selected, recover_from="test-audit")
    with pytest.raises(ValueError, match="selected version"):
        kernel.audit(root.snapshot_id, evaluation_id="recovered-test", recover_from="test-audit")
    with pytest.raises(ValueError, match="committed source"):
        kernel.audit(selected, evaluation_id="recovered-test", recover_from="unrecorded")
    with pytest.raises(RuntimeError, match="facility failed: manual-test"):
        kernel.evaluate_owned(selected, "test", evaluation_id="manual-test", initialization={})
    with pytest.raises(ValueError, match="incomplete Test audit"):
        kernel.audit(selected, evaluation_id="recovered-test", recover_from="manual-test")
    with pytest.raises(ValueError, match="belongs to another request"):
        kernel.audit(selected, evaluation_id="manual-test", recover_from="test-audit")

    failing = False
    dispatched = len(evaluation_log.read_text().splitlines())
    run = PreparedRun(kernel, root, {})
    recovered = run.audit(selected, evaluation_id="recovered-test", recover_from="test-audit")
    assert recovered["complete"] and recovered["recovered_from"] == "test-audit"
    assert recovered["conditions_id"] == source_report["conditions_id"]
    assert recovered["items"][0] == source_report["items"][0]
    assert recovered["metrics"] == {"score": 1.0}
    assert evaluation_log.read_text().splitlines()[dispatched:] == [
        "execute:test-2",
        "grade:test-2",
        "execute:test-3",
        "grade:test-3",
    ]
    assert kernel.archive.evaluation("test-audit") == source
    assert EvaluationRecorder(kernel.archive).load("test-audit")[-1]["report"] == source_report
    assert kernel.run(root) == result
    before = evaluation_log.read_text()
    assert kernel.audit(selected, evaluation_id="recovered-test", recover_from="test-audit") == recovered
    assert evaluation_log.read_text() == before


@pytest.mark.usefixtures("direct_evaluation")
def test_recover_managed_train_preserves_rollout_and_resumes_after_binding(tmp_path, monkeypatch):
    from corsi.report.reporting import _train_batches

    kernel, root = make_kernel(tmp_path, mode="no_change", primary_metric="score")
    more_tasks = tuple(Task(t, t, "train", {"input": t}) for t in ("train-2", "train-3"))
    kernel.tasks += more_tasks
    evaluation_log = tmp_path / "eval.log"
    ops_log = tmp_path / "ops.log"
    source_id, destination = "attempt-0:train", "attempt-0:train:recovery:1"
    recover_train = source_id, destination
    recovery_key = f"train-recovery:{source_id}"
    execute = Target.execute
    failing = True

    def target(self, snapshot_id, task, *, timeout):
        if task.task_id == "train-2" and failing:
            raise AdapterError("Target unavailable", fatal=True)
        response = execute(self, snapshot_id, task, timeout=timeout)
        response["token_usage"]["complete"] = True
        return response

    monkeypatch.setattr(Target, "requires_usage", True, raising=False)
    monkeypatch.setattr(Target, "execute", target)
    identity = dict(
        config={"orchestrator": {"use": "default"}},
        started_at=time.time(),
        deadline=time.time() + 300,
    )
    run = PreparedRun(kernel, root, identity)
    with pytest.raises(ValueError, match="requires an existing evolution run"):
        run.run(recover_train=recover_train)
    with pytest.raises(RuntimeError, match="facility failed: attempt-0:train$"):
        run.run()
    source = kernel.archive.evaluation(source_id)
    original_facts = EvaluationRecorder(kernel.archive).load(source_id)
    train = original_facts[-1]["report"]
    baseline = kernel.archive.evaluation("baseline")
    rollout_plan = kernel.journal.get("attempt-0:rollout")
    assert [item["status"] for item in train["items"]] == ["graded", "error", "not_started"]
    assert not train["complete"]
    assert kernel.journal.get("call:attempt-0:diagnose:identity") is None
    assert _train_batches(kernel.archive, kernel.archive.history(), []) == []
    assert ops_log.read_text().splitlines() == ["select", "rollout"]
    with pytest.raises(ValueError, match="distinct recovery ID"):
        run.run(recover_train=(source_id, "test-audit"))

    def reject_invalid_source(self, plan):
        assert plan["recovered_from"] == source_id and plan["attempt_id"] == "attempt-0"
        raise ValueError("source evaluation facts do not match")

    before = evaluation_log.read_text().splitlines()
    with monkeypatch.context() as invalid:
        invalid.setattr(EvaluationRecorder, "recovery_items", reject_invalid_source)
        with pytest.raises(ValueError, match="source evaluation facts do not match"):
            run.run(recover_train=recover_train)
    assert kernel.journal.get(recovery_key) is None
    assert kernel.archive.evaluation(destination) is None
    assert evaluation_log.read_text().splitlines() == before

    def reject_unconfirmed_execution():
        raise OSError("old execution termination unconfirmed")

    with monkeypatch.context() as unconfirmed:
        unconfirmed.setattr(kernel.executor, "reconcile", reject_unconfirmed_execution)
        with pytest.raises(OSError, match="old execution termination unconfirmed"):
            run.run(recover_train=recover_train)
    assert kernel.journal.get(recovery_key) is None

    def interrupt_after_binding(*args):
        assert kernel.journal.get(recovery_key)["destination"] == destination
        raise OSError("interrupted after selecting the replacement evaluation")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(kernel.orchestrator.algorithm, "run", interrupt_after_binding)
        with pytest.raises(OSError, match="interrupted after selecting"):
            run.run(recover_train=recover_train)
    assert evaluation_log.read_text().splitlines() == before
    assert kernel.archive.evaluation(destination) is None
    with pytest.raises(ValueError, match="already selected another destination"):
        run.run(recover_train=(source_id, f"{source_id}:recovery:2"))

    run.close()
    kernel.close()
    kernel, root = make_kernel(tmp_path, mode="no_change", primary_metric="score")
    kernel.tasks += more_tasks
    run = PreparedRun(kernel, root, identity)
    failing = False
    result = run.run()
    assert result["reason"] == "attempt_limit"
    assert ops_log.read_text().splitlines() == ["select", "rollout", "diagnose", "optimize"]
    assert evaluation_log.read_text().splitlines()[len(before) :] == [
        "execute:train-2",
        "grade:train-2",
        "execute:train-3",
        "grade:train-3",
    ]
    recovered_facts = EvaluationRecorder(kernel.archive).load(destination)
    recovered = recovered_facts[-1]["report"]
    assert recovered["complete"] and recovered["recovered_from"] == source_id
    assert recovered["conditions"] == train["conditions"]
    assert recovered["items"][0] == train["items"][0]
    assert recovered_facts[0]["run_deadline"] == original_facts[0]["run_deadline"]
    assert recovered_facts[0]["run_deadline"] == identity["deadline"]
    assert kernel.journal.get("attempt-0:rollout") == rollout_plan
    assert kernel.archive.evaluation("baseline") == baseline
    assert kernel.archive.evaluation(source_id) == source
    assert EvaluationRecorder(kernel.archive).load(source_id) == original_facts
    terminal = kernel.journal.get("call:attempt-0:rollout:terminal")
    assert terminal["status"] == "completed"
    assert kernel.archive.evaluation(destination) is not None
    assert kernel.journal.get(recovery_key)["destination"] == destination
    fields = dict(recovered, invocation="kernel")
    assert _train_batches(kernel.archive, kernel.archive.history(), [fields]) == [
        dict(attempt_id="attempt-0", evaluation_id=destination, source_run_id=kernel.archive.run_id, valid=3)
    ]
    assert kernel.archive.evaluation(destination)["event"]["call_id"] == "attempt-0:rollout"
    assert kernel.archive.evaluation(destination)["event"]["attempt_id"] == "attempt-0"
    with pytest.raises(ValueError, match="reserved for managed Train recovery"):
        run.audit(result["selected_version"], evaluation_id=f"{source_id}:recovery:2")
    before = evaluation_log.read_text()
    assert run.run(recover_train=recover_train) == result
    assert evaluation_log.read_text() == before
