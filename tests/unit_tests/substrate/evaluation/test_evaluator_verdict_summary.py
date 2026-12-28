# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests wiring NO_VERDICT and judged_mean_score into Evaluator and EvalReport."""

from __future__ import annotations

import copy

import pytest

from corsi.contracts.benchmark import AdapterError, Task, metric
from corsi.contracts.evaluation import validate_report
from corsi.kernel.evaluation.evaluator import Evaluator, Recovery
from corsi.kernel.evaluation.outcomes import (
    NoVerdictCategory,
    VerdictState,
    outcome_from_task_eval_result,
    verdict_summary_from_items,
)
from tests.support.benchmark import evaluation_prepared

pytestmark = pytest.mark.unit


class _AccuracyTarget:
    metering = "external"
    execution_timeout = 2

    def execute(self, snapshot_id: str, task: Task, *, timeout: float) -> dict:
        if task.task_id == "t3":
            raise AdapterError("sandbox infra unavailable", retryable=True)
        return {"output": {"task": task.task_id}, "elapsed": 0.05, "status": "completed"}


class _AccuracyBenchmark:
    grading_timeout = 2
    grader_id = "accuracy-grader-v1"
    runtime_id = "accuracy-runtime-v1"
    metrics = {
        "accuracy": metric(
            "Accuracy",
            "Binary task accuracy",
            unit="fraction",
            direction="maximize",
            aggregation="mean",
            failure_score=0.0,
        )
    }
    failure_scores = {"accuracy": 0.0}

    def grade(self, task: Task, output: dict, *, timeout: float) -> dict:
        score = 1.0 if task.task_id == "t1" else 0.0
        return {"scores": {"accuracy": score}, "artifacts": []}


def test_evaluator_reports_judged_mean_score_without_coercing_no_verdict() -> None:
    tasks = (
        Task("t1", "c1", "val", {"prompt": "one"}),
        Task("t2", "c2", "val", {"prompt": "two"}),
        Task("t3", "c3", "val", {"prompt": "three"}),
    )
    benchmark = _AccuracyBenchmark()
    target = _AccuracyTarget()
    facts: list[dict] = []

    evaluator = Evaluator(
        tasks,
        target,
        benchmark,
        facts.append,
        prepared=evaluation_prepared(benchmark, tasks),
        sleep=lambda _: None,
    )
    report = evaluator.evaluate(
        run_id="run-1",
        evaluation_id="eval-1",
        snapshot_id="snap-1",
        split="val",
        recovery=Recovery(max_retries=1, initial_delay=0, max_delay=0),
    )

    # Legacy aggregate includes failure_scores={"accuracy": 0.0} -> (1.0 + 0.0 + 0.0) / 3.
    assert report["metrics"]["accuracy"] == pytest.approx(1.0 / 3.0)
    # Two-stage verdict summary ignores the NO_VERDICT infra error while keeping legitimate GRADED(0.0).
    assert report["judged_mean_score"] == pytest.approx(0.5)
    assert report["no_verdict_count"] == 1
    assert report["guardrail_rejected_count"] == 0
    validate_report(report)

    # Backward compatibility: legacy reports omitting the 3 optional verdict keys still validate.
    legacy_report = copy.deepcopy(report)
    for key in ("judged_mean_score", "no_verdict_count", "guardrail_rejected_count"):
        legacy_report.pop(key)
    validate_report(legacy_report)


@pytest.mark.parametrize(
    ("bad_field", "bad_value"),
    [
        ("judged_mean_score", float("nan")),
        ("judged_mean_score", True),
        ("judged_mean_score", "0.5"),
        ("no_verdict_count", -1),
        ("no_verdict_count", True),
        ("no_verdict_count", 1.5),
        ("guardrail_rejected_count", -1),
        ("guardrail_rejected_count", False),
    ],
)
def test_validate_report_rejects_invalid_optional_verdict_summary_fields(bad_field: str, bad_value: object) -> None:
    tasks = (Task("t1", "c1", "val", {"prompt": "one"}),)
    benchmark = _AccuracyBenchmark()
    evaluator = Evaluator(
        tasks,
        _AccuracyTarget(),
        benchmark,
        lambda _: None,
        prepared=evaluation_prepared(benchmark, tasks),
        sleep=lambda _: None,
    )
    base_report = evaluator.evaluate(
        run_id="run-1",
        evaluation_id="eval-ok",
        snapshot_id="snap-1",
        split="val",
    )

    none_mean = copy.deepcopy(base_report)
    none_mean["judged_mean_score"] = None
    validate_report(none_mean)

    broken = copy.deepcopy(base_report)
    broken[bad_field] = bad_value
    with pytest.raises(ValueError):
        validate_report(broken)


def test_outcome_from_task_eval_result_and_all_no_verdict_summary() -> None:
    graded_zero = outcome_from_task_eval_result(
        {"task_id": "t2", "repetition": 0, "status": "graded", "scores": {"accuracy": 0.0}},
        "accuracy",
    )
    assert graded_zero.verdict_state == VerdictState.GRADED
    assert graded_zero.has_verdict is True
    assert graded_zero.score == 0.0

    timed_out = outcome_from_task_eval_result(
        {
            "task_id": "t3",
            "repetition": 0,
            "status": "error",
            "reason": "Adapter exceeded its time limit",
            "failed_stage": "execute",
            "calls": [],
        },
        "accuracy",
    )
    assert timed_out.verdict_state == VerdictState.NO_VERDICT
    assert timed_out.has_verdict is False
    assert timed_out.score is None
    assert timed_out.failure_category == NoVerdictCategory.EXEC_TIMEOUT_124

    preflight_err = outcome_from_task_eval_result(
        {
            "task_id": "t4",
            "repetition": 0,
            "status": "not_started",
            "reason": "Evaluation stopped before this item started",
        },
        "accuracy",
    )
    assert preflight_err.verdict_state == VerdictState.NO_VERDICT
    assert preflight_err.failure_category == NoVerdictCategory.PREFLIGHT_UNAVAILABLE
    assert preflight_err.agent_execution == "not_executed"

    bad_grade = outcome_from_task_eval_result(
        {"task_id": "t5", "repetition": 0, "status": "error", "failed_stage": "grade", "reason": "bad json"},
        "accuracy",
    )
    assert bad_grade.verdict_state == VerdictState.NO_VERDICT
    assert bad_grade.failure_category == NoVerdictCategory.VERIFIER_OUTPUT_INVALID

    all_no_verdict = verdict_summary_from_items(
        [
            {"task_id": "t3", "repetition": 0, "status": "error", "failed_stage": "execute", "reason": "down"},
            {"task_id": "t4", "repetition": 0, "status": "cancelled", "reason": "cancelled or deadline"},
        ],
        "accuracy",
    )
    assert all_no_verdict == {
        "judged_mean_score": None,
        "no_verdict_count": 2,
        "guardrail_rejected_count": 0,
    }


def test_retry_policy_guardrail_cancel_token_and_working_limit_outcomes() -> None:
    from corsi.substrate.execution.retry_policy import CancelToken, RetryPolicy

    calls = 0

    class _ScopeTarget:
        metering = "external"
        execution_timeout = 2

        def execute(self, snapshot_id: str, task: Task, *, timeout: float) -> dict:
            nonlocal calls
            calls += 1
            if task.task_id == "t1":
                raise AdapterError("Scope violation: modified .git/hooks", retryable=True)
            return {"output": {"task": task.task_id}, "elapsed": 0.05, "status": "completed"}

    tasks = (
        Task("t1", "c1", "val", {"prompt": "one"}),
        Task("t2", "c2", "val", {"prompt": "two"}),
    )
    benchmark = _AccuracyBenchmark()
    evaluator = Evaluator(
        tasks,
        _ScopeTarget(),
        benchmark,
        lambda _: None,
        prepared=evaluation_prepared(benchmark, tasks),
        sleep=lambda _: None,
        retry_policy=RetryPolicy(),
    )
    report = evaluator.evaluate(
        run_id="run-guard",
        evaluation_id="eval-guard",
        snapshot_id="snap-guard",
        split="val",
        recovery=Recovery(max_retries=2, initial_delay=0, max_delay=0),
    )
    # ScopeViolation must be excluded from retry (only 1 attempt for t1, 1 for t2) and mapped to GUARDRAIL_REJECTED.
    assert calls == 2
    assert report["guardrail_rejected_count"] == 1
    assert report["no_verdict_count"] == 0
    assert report["judged_mean_score"] == pytest.approx(0.0)

    cancel_token = CancelToken()
    cancel_token.cancel("stale_generation_pruned")
    cancelled_out = outcome_from_task_eval_result(
        {"task_id": "t3", "repetition": 0, "status": "cancelled", "reason": cancel_token.reason or ""},
        "accuracy",
    )
    assert cancelled_out.verdict_state == VerdictState.NO_VERDICT
    assert cancelled_out.failure_category == NoVerdictCategory.CANCELLED

    working_out = outcome_from_task_eval_result(
        {
            "task_id": "t4",
            "repetition": 0,
            "status": "error",
            "failed_stage": "execute",
            "reason": "Execution exceeded working_limit",
        },
        "accuracy",
    )
    assert working_out.verdict_state == VerdictState.NO_VERDICT
    assert working_out.failure_category == NoVerdictCategory.EXEC_TIMEOUT_124
