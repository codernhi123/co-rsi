# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated default pipeline edges and game group evaluation plan contracts."""

import json
from types import SimpleNamespace

import pytest

from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder
from tests.support.operator_pipeline import make_kernel


@pytest.mark.usefixtures("direct_evaluation")
@pytest.mark.parametrize(
    ("operations", "status"),
    [
        ([], "no_change"),
        ([dict(op="write", path="main.py", content="def bad(:")], "rejected_filter"),
    ],
)
def test_unchanged_or_invalid_candidate_keeps_parent(tmp_path, operations, status):
    kernel, root = make_kernel(tmp_path, response=json.dumps(dict(operations=operations)))
    result = kernel.run(root)
    assert result["versions"] == [root.snapshot_id]
    event = kernel.archive.get("attempt-0:terminal")["event"]
    assert event["status"] == status
    if status == "no_change":
        assert event["reason"] == "No actual diff"
        assert result["usage"]["known_tokens"] == 30
    assert kernel.snapshots.load(root.snapshot_id) == root


@pytest.mark.usefixtures("direct_evaluation")
def test_model_budget_stops_before_filter(tmp_path):
    kernel, root = make_kernel(tmp_path, token_limit=30, fail_all=True)
    result = kernel.run(root)
    baseline = EvaluationRecorder(kernel.archive).load("baseline")[-1]["report"]
    assert baseline["complete"] and baseline["coverage"] == 0
    assert baseline["failure_scored"] == baseline["planned"] == 2
    assert result["reason"] == "budget_exhausted" and result["versions"] == [root.snapshot_id]
    assert result["usage"]["known_tokens"] == 30
    assert kernel.journal.get("attempt-0:filter:start:0") is None


def test_fixed_group_evaluation_plan_across_rounds():
    from corsi.adapters.benchmark.games.kitchen.benchmark import Benchmark
    from corsi.adapters.benchmark.games.kitchen.rules import ROLES
    from corsi.orchestration.orchestrator.artifact_group import Orchestrator, _tasks, normalize_config

    plans = []

    class StopAtEvaluation(Exception):
        pass

    class Runtime:
        run_id = "offline-seed-test"
        tasks = [SimpleNamespace(**t, seed=t["public_input"]["seed"]) for t in Benchmark.prepare({}, None)["tasks"]]

        def load_record(self, key):
            return None

        def record(self, key, value):
            plans.append(value)
            return value

        def evaluate(self, *args, **kwargs):
            raise StopAtEvaluation

    config = normalize_config(dict(evaluation_seed=17))
    for index in (0, 7):  # test-lint: allow-loop (compares recorded plans from two rounds in one Runtime)
        with pytest.raises(StopAtEvaluation):
            Orchestrator().round(
                Runtime(), f"round-{index}", index, "parent", [dict(id=r) for r in ROLES], {}, config, previous=None
            )
    assert plans[0]["seed"] == plans[1]["seed"] == 17
    assert plans[0]["orders"] == plans[1]["orders"]
    for plan in plans:
        tasks = _tasks(Runtime(), plan)
        assert len(tasks) == 12
        assert [t.public_input["seed"] for t in tasks] == [101] * 4 + [211] * 4 + [307] * 4
