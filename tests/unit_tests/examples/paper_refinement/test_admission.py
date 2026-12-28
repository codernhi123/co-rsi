# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Paper task behavior with the managed artifact operators."""

import pytest

from corsi.contracts.validation import OperatorConfigurationError
from corsi.orchestration.operator.gate.task_function import TaskFunctionGate
from tests.unit_tests.examples.paper_refinement.revision_cases import summary

pytestmark = pytest.mark.unit

GATE = dict(module="examples.paper_refinement.src.gate", name="admit", normalize_parameters="normalize_parameters")


@pytest.mark.parametrize(
    "child,parent,outcome,kw,prefix,accepted",
    [
        (dict(l1_valid=0), {}, "candidate_win", {}, "abstain:l1_invalid", False),
        (dict(l1_composite=6.0), {}, "candidate_win", {}, "accept;", True),
        (dict(l1_composite=6.0), {}, "skipped", {}, "abstain:l2_skipped", False),
    ],
)
def test_gate_rules(child, parent, outcome, kw, prefix, accepted):  # PAPER-V21
    d = TaskFunctionGate(GATE, kw).decide_paired(summary(**child), summary(**parent), {"outcome": outcome}, None)
    assert d.accepted is accepted and d.reason.startswith(prefix)
    if prefix.startswith(("accept", "reject:tie", "reject:parent", "abstain:pos", "abstain:inv")):
        assert "l2_reference=parent" in d.reason
    assert f'"l2": "{outcome}"' in d.reason


def test_gate_rejects_bad_inputs_and_config(tmp_path):
    gate = TaskFunctionGate(GATE)
    win = {"outcome": "candidate_win"}
    with pytest.raises(OperatorConfigurationError, match="evaluation.pairwise"):
        gate.decide(summary(l1_composite=6.0), summary(), None)
    with pytest.raises(OperatorConfigurationError):
        gate.decide_paired(summary(split="train"), summary(), win, None)
    with pytest.raises(OperatorConfigurationError):
        gate.decide_paired(summary(complete=False), summary(), win, None)
    bad = summary()
    del bad["metrics"]["l1_valid"]
    with pytest.raises(OperatorConfigurationError):
        gate.decide_paired(bad, summary(), win, None)
    with pytest.raises(OperatorConfigurationError, match="metrics must contain finite"):
        gate.decide_paired(summary(l1_composite=float("nan")), summary(), win, None)
    with pytest.raises(OperatorConfigurationError):
        gate.decide_paired(summary(l1_composite=6.0), summary(), {"outcome": "win"}, None)
    with pytest.raises(OperatorConfigurationError):
        gate.decide_paired(summary(l1_composite=6.0), summary(), "candidate_win", None)
    assert TaskFunctionGate.normalize_config(dict(function=GATE), base_dir=tmp_path)["parameters"] == dict(
        l1_min_delta=0.0, accept_tie=False
    )


@pytest.mark.parametrize("cfg", [dict(l1_min_delta=-1), dict(accept_tie="no")])
def test_gate_rejects_bad_config(tmp_path, cfg):
    with pytest.raises(OperatorConfigurationError):
        TaskFunctionGate.normalize_config(dict(function=GATE, parameters=cfg), base_dir=tmp_path)
