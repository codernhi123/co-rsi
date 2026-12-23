# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Gate decisions use the original metric values."""

import json

import pytest

from corsi.contracts.models import OperatorContext
from corsi.orchestration.operator.gate.simple_hillclimb_gate import SimpleHillclimbGate

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "direction,parent,child,accepted",
    [
        ("maximize", 1, 1, True),
        ("minimize", 1, 1, True),
        ("maximize", 1.000000001, 1, False),
        ("minimize", 1, 1.000000001, False),
    ],
)
def test_gate_uses_unsmoothed_values(direction, parent, child, accepted):
    def report(value):
        return dict(split="val", complete=True, metrics={"score": value})

    result = SimpleHillclimbGate().decide(
        report(child),
        report(parent),
        OperatorContext(call_id="a", config=dict(primary_metric="score", direction=direction)),
    )
    assert result.accepted is accepted
    assert json.loads(result.reason)["parent"] == parent
