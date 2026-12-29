# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import pytest

from corsi.contracts.models import OperatorContext, ScopeView
from examples.cannbench.src.checks import check_artifact
from examples.cannbench.src.gate import admit, admit_exploration


def report(score=50, correct=1, status="graded", complete=True):
    return dict(
        split="val",
        complete=complete,
        conditions={"identity": "fixed"},
        metrics=dict(score=score, correct=correct),
        items=[dict(status=status, scores=dict(correct=correct))],
    )


def test_task_gate_preserves_formal_correctness_and_gain():
    score, correct, status, complete, accepted = 90, 0.9, "graded", True, False
    assert admit(report(score, correct, status, complete), report(), pairwise=None, ctx=None).accepted is accepted


def test_task_gate_rejects_changed_conditions():
    child = report(60)
    child["conditions"] = {"identity": "different"}
    with pytest.raises(ValueError, match="Incomparable"):
        admit(child, report(), pairwise=None, ctx=None)


def test_exploration_retains_slower_correct_versions():
    score, correct, complete, accepted = 20, 1, True, True
    assert (
        admit_exploration(report(score, correct, complete=complete), report(), pairwise=None, ctx=None).accepted
        is accepted
    )


@pytest.mark.parametrize(
    "change,accepted",
    [
        ({"project/kernel.cpp": b"new"}, True),
        ({"context/cases.csv": b"changed"}, False),
    ],
)
def test_task_filter_checks_source_delivery(change, accepted):
    paths = ("project/build.sh", "project/setup.py", "project/cann_bench/__init__.py", "project/kernel.cpp")
    files = dict.fromkeys(paths, b"original")
    parent = ScopeView("parent", files)
    candidate = ScopeView("candidate", dict(files, **change))
    context = OperatorContext(call_id="source-delivery")
    assert check_artifact(parent, candidate, (), None, context).accepted is accepted
