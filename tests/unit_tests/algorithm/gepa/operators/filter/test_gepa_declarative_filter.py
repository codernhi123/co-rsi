# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Declarative GEPA minibatch filter execution via typed FilterInput fields (no OperatorBindings)."""

import json

import pytest

from corsi.algorithm.gepa.operators.filter.gepa_minibatch_guard import GEPAMinibatchGuard
from corsi.algorithm.gepa.orchestrator import _filter_requires_candidate_report
from corsi.contracts.models import FilterInput, OperatorContext, ScopeView
from corsi.contracts.validation import InvalidEvaluationResult
from tests.support.rollout_report import report

pytestmark = pytest.mark.unit


def test_gepa_minibatch_guard_declares_candidate_report_requirement():
    assert GEPAMinibatchGuard.requires_candidate_report is True
    spec = {
        "module": "corsi.algorithm.gepa.operators.filter.gepa_minibatch_guard",
        "name": "GEPAMinibatchGuard",
    }
    assert _filter_requires_candidate_report(spec) is True
    assert _filter_requires_candidate_report([spec]) is True
    assert _filter_requires_candidate_report(None) is False


@pytest.mark.parametrize(
    "criterion,parent_scores,child_scores,accepted,action",
    [
        ("strict_improvement", (1, 0), (1, 0), False, "reject"),
        ("improvement_or_equal", (1, 0), (1, 0), True, "accept"),
    ],
)
def test_gepa_minibatch_guard_run_compares_candidate_report(
    criterion, parent_scores, child_scores, accepted, action
):
    request = FilterInput(
        parent=ScopeView("parent", {}),
        candidate=ScopeView("child", {}),
        diff=(),
        rollout=report("parent", scores=parent_scores),
        candidate_values={"prompt": "new"},
        reference_values=({"prompt": "old"},),
        candidate_report=report("child", scores=child_scores),
    )
    ctx = OperatorContext(
        call_id="attempt-0:filter",
        config=dict(
            primary_metric="score",
            direction="maximize",
            population=json.dumps(dict(acceptance_criterion=criterion)),
        ),
    )
    decision = GEPAMinibatchGuard().run(request, ctx)
    assert decision.accepted is accepted
    assert decision.action == action
    assert "Train minibatch gain=" in decision.reason


def test_gepa_minibatch_guard_run_rejects_duplicate_before_minibatch_compare():
    request = FilterInput(
        parent=ScopeView("parent", {}),
        candidate=ScopeView("child", {}),
        diff=(),
        rollout=report("parent"),
        candidate_values={"prompt": "same"},
        reference_values=({"prompt": "same"},),
        candidate_report=report("foreign"),
    )
    ctx = OperatorContext(
        call_id="attempt-0:filter",
        config=dict(
            primary_metric="score",
            direction="maximize",
            population=json.dumps(dict(acceptance_criterion="strict_improvement")),
        ),
    )
    decision = GEPAMinibatchGuard().run(request, ctx)
    assert not decision.accepted
    assert decision.action == "reject"
    assert decision.reason == "duplicate_instruction"


def test_gepa_minibatch_guard_run_raises_on_incomparable_candidate_report():
    child = report("child")
    child["conditions"]["seed"] = 99
    request = FilterInput(
        parent=ScopeView("parent", {}),
        candidate=ScopeView("child", {}),
        diff=(),
        rollout=report("parent"),
        candidate_values={"prompt": "new"},
        reference_values=({"prompt": "old"},),
        candidate_report=child,
    )
    ctx = OperatorContext(
        call_id="attempt-0:filter",
        config=dict(
            primary_metric="score",
            direction="maximize",
            population=json.dumps(dict(acceptance_criterion="strict_improvement")),
        ),
    )
    with pytest.raises(InvalidEvaluationResult, match="Incomparable Train probe conditions"):
        GEPAMinibatchGuard().run(request, ctx)
