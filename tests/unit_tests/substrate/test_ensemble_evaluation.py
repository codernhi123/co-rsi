# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Verify archived execution reuse and Benchmark scoring on the ensemble path."""

from copy import deepcopy
from unittest.mock import Mock

import pytest

from corsi.contracts.benchmark import Task, metric
from corsi.contracts.evaluation import validate_comparable, validate_report
from corsi.kernel.evaluation.ensemble import evaluate_ensemble, extract_first_order_predictions
from corsi.kernel.evaluation.evaluator import Evaluator
from tests.support.benchmark import evaluation_prepared
from tests.support.evaluation import Benchmark, Target


class EnsembleBenchmark(Benchmark):
    metrics = {"score": metric("Score", "Correctness", failure_score=0.25)}

    def grade(self, task, result, *, timeout):
        assert (result["task_id"], result["content_id"], result["repetition"]) == (
            task.task_id, task.content_id, task.repetition,
        )
        assert timeout == self.grading_timeout
        output = result.get("answer", result["payload"])
        return dict(scores={"score": float(output == task.public_input["answer"])}, artifacts=[])


@pytest.fixture
def ensemble_case():
    tasks = (
        Task("one", "content-1", "val", {"answer": "one"}),
        Task("two", "content-2", "val", {"answer": "two"}),
    )
    target, benchmark = Target(), EnsembleBenchmark()
    target.execute = Mock(side_effect=lambda snapshot, task, **kwargs: dict(
        output=task.public_input["answer"] if snapshot == "right" else "wrong", elapsed=0.1, status="completed",
    ))
    prepared = evaluation_prepared(benchmark, tasks)
    prepared["conditions"]["execution"] = {"result": {"kind": "text"}}
    original = target.execute.side_effect

    def execute(snapshot, task, **kwargs):
        result = original(snapshot, task, **kwargs)
        result.update(answer=result.pop("output"), output=None)
        return result

    target.execute.side_effect = execute
    evaluator = Evaluator(tasks, target, benchmark, lambda fact: None, prepared=prepared)
    members = [
        evaluator.evaluate(run_id="run", evaluation_id=name, snapshot_id=name, split="val", repetitions=2, seed=10)
        for name in ("wrong", "right")
    ]
    target.execute.reset_mock(side_effect=True)
    target.execute.side_effect = AssertionError("Target was called during ensemble evaluation")
    return dict(tasks=tasks, benchmark=benchmark, prepared=prepared, member_reports=members), target


def _evaluate(case, facts, **kwargs):
    code = b"""
def ensemble(payload):
    assert set(payload) == {"task_id", "repetition", "public_input", "member_predictions"}
    return payload["member_predictions"][-1]["output"]
"""
    return evaluate_ensemble(
        run_id="run", evaluation_id="ensemble", aggregator_snapshot_id="aggregator", split="val",
        aggregator_files={"ensemble.py": code}, save=facts.append, **case, **kwargs,
    )


def test_ensemble_executes_real_hook_without_target_calls(ensemble_case):
    case, target = ensemble_case
    facts = []
    report = _evaluate(case, facts)
    target.execute.assert_not_called()
    validate_report(report)
    validate_comparable(report, case["member_reports"][0])
    assert report["aggregator_snapshot_id"] == "aggregator"
    assert report["ensemble_members"] == [
        {"snapshot_id": name, "evaluation_id": name} for name in ("wrong", "right")
    ]
    assert report["metrics"] == {"score": 1.0}
    assert report["valid"] == report["planned"] == 4
    assert facts[-1] == {"kind": "report", "report": report}


def test_extracts_latest_successful_output_by_repetition(ensemble_case):
    case, _ = ensemble_case
    members = deepcopy(case["member_reports"])
    members[1]["items"][0]["calls"].append(
        {"stage": "execute", "error": "failed", "result": {"status": "completed", "answer": "ignore"}},
    )
    members[1]["items"][1]["calls"] = []
    predictions = extract_first_order_predictions(members, ["one"])
    assert predictions == {
        ("one", 0): [
            {"snapshot_id": name, "evaluation_id": name, "output": output}
            for name, output in (("wrong", "wrong"), ("right", "one"))
        ],
        ("one", 1): [{"snapshot_id": "wrong", "evaluation_id": "wrong", "output": "wrong"}],
    }


def test_hook_failure_scores_only_affected_repetition(ensemble_case):
    case, target = ensemble_case
    facts = []

    def hook(files, entrypoint, payload, **kwargs):
        if payload["task_id"] == "one" and payload["repetition"] == 0:
            raise RuntimeError("aggregator failed")
        return payload["member_predictions"][-1]["output"]

    report = _evaluate(case, facts, hook_runner=hook)
    target.execute.assert_not_called()
    validate_comparable(report, case["member_reports"][0])
    assert report["failure_scored"] == 1
    assert report["items"][0]["failed_stage"] == "execute"
    assert report["items"][0]["scores"] == {"score": 0.25}
    assert report["items"][0]["score_source"] == "failure"
    assert report["metrics"] == {"score": 0.8125}


def test_invalid_task_score_uses_failure_scores(ensemble_case):
    case, _ = ensemble_case
    case["benchmark"].grade = Mock(return_value={"scores": {"score": True}, "artifacts": []})
    report = _evaluate(case, [], hook_runner=lambda *args, **kwargs: "one")
    assert report["failure_scored"] == report["planned"] == 4
    assert report["items"][0]["failed_stage"] == "grade"
    assert report["metrics"] == {"score": 0.25}


@pytest.mark.parametrize(("fields", "error"), [
    ({"aggregator_snapshot_id": "unrelated"}, "aggregator snapshot"),
    ({"aggregator_snapshot_id": ""}, "aggregator snapshot"),
    ({"ensemble_members": []}, "ensemble members"),
    ({"ensemble_members": [None]}, "ensemble members"),
    ({"ensemble_members": [{"snapshot_id": "snapshot", "evaluation_id": 0}]}, "ensemble members"),
])
def test_optional_ensemble_fields_are_validated(ensemble_case, fields, error):
    case, _ = ensemble_case
    baseline = case["member_reports"][0]
    validate_report(baseline)
    with pytest.raises(ValueError, match=error):
        validate_report({**baseline, **fields})
