# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import pytest

from corsi.contracts.models import OperatorContext
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.gate.retention_cost_gate import RetentionCostGate
from tests.support.rollout_report import report

CTX = OperatorContext(call_id="a", config=dict(primary_metric="score", direction="maximize"))


pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "scores,costs,min_gain,retention,max_cost,accepted",
    [
        ((1, 1), (1, 1), 0, 1, 2, True),
        ((0, 2), (1, 1), 0, 1, 2, False),
        ((1, 1), (3, 3), 0, 1, 2, False),
    ],
)
def test_each_gate_constraint_is_independent(scores, costs, min_gain, retention, max_cost, accepted):
    gate = RetentionCostGate("target_cost", 1, retention, min_gain, max_cost)
    assert gate.decide(report("child", scores, costs, "val"), report(split="val"), CTX).accepted is accepted


def test_empty_solved_set_and_missing_cost():
    gate = RetentionCostGate("target_cost", 1, 1, 0, 2)
    parent = report(scores=(0, 0), split="val")
    child = report("child", split="val")
    assert gate.decide(child, parent, CTX).accepted
    del child["metrics"]["target_cost"]
    with pytest.raises(InvalidOperatorOutput):
        gate.decide(child, parent, CTX)


def test_all_repetitions_must_pass():
    gate = RetentionCostGate("target_cost", 1, 1, 0, 2)
    parent = report(scores=(1, 1), split="val")
    child = report("child", scores=(1, 1), split="val")
    for value in (parent, child):
        value["conditions"]["repetitions"] = 2
        value["items"] += [dict(item, repetition=1) for item in value["items"]]
    child["items"][-1]["scores"] = dict(score=0, target_cost=1)
    assert not gate.decide(child, parent, CTX).accepted
