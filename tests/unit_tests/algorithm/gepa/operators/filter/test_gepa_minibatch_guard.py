# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""GEPA screening consumes one bound candidate probe and the parent rollout."""

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from corsi.algorithm.gepa.operators.filter.gepa_minibatch_guard import GEPAMinibatchGuard
from corsi.contracts.interfaces import FilterContext
from corsi.contracts.models import FileState, OperatorContext, ScopeSpec, ScopeView
from corsi.contracts.validation import InvalidEvaluationResult
from corsi.kernel.dispatch.worker import encode
from corsi.orchestration.operators import OperatorBindings
from corsi.substrate.metering.llm_meter import BudgetExhausted
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot
from tests.support.rollout_report import report

pytestmark = pytest.mark.unit


def test_duplicate_instruction_uses_bound_snapshot_values(tmp_path):
    instruction = b"root\r\n"
    path = "prompts/system.md"
    snapshots = SnapshotStore(tmp_path, FileRules(lambda name: name == path, "instruction"))
    parent = snapshots.save(build_snapshot({path: FileState(b"root")}))
    candidate = snapshots.save(build_snapshot({path: FileState(instruction)}, parent=parent))
    kernel = SimpleNamespace(
        snapshots=snapshots,
        scope=ScopeGuard(ScopeSpec(editable_globs=(path,))),
        operators={
            "optimize": {"config": {"optimization_object": {"kind": "instruction", "paths": [path]}}},
            "filter": {
                "module": "corsi.algorithm.gepa.operators.filter.gepa_minibatch_guard",
                "name": "GEPAMinibatchGuard",
            },
        },
        change_history=lambda history: history,
    )
    _, args, _ = OperatorBindings(kernel).filter.prepare(
        dict(
            attempt="a",
            parent=parent.snapshot_id,
            mutation=dict(snapshot_id=candidate.snapshot_id, diff=encode(())),
            report=report(parent.snapshot_id),
            history=(),
            ctx=OperatorContext(call_id="a"),
            comparison_versions=(parent.snapshot_id,),
        )
    )
    parent_view, candidate_view, diff, rollout, context = args
    assert parent_view.files[path] == b"root"
    assert candidate_view.files[path] == instruction
    assert context.inputs == dict(candidate_values={path: "root"}, reference_values=[{path: "root"}])
    probe = Mock()
    decision = GEPAMinibatchGuard().check(parent_view, candidate_view, diff, rollout, replace(context, probe=probe))
    assert not decision.accepted
    assert decision.reason == "duplicate_instruction"
    probe.run.assert_not_called()


@pytest.mark.parametrize(
    "criterion,parent_scores,child_scores,accepted",
    [
        ("strict_improvement", (1, 0), (1, 0), False),
        ("improvement_or_equal", (1, 0), (1, 0), True),
    ],
)
def test_bound_probe_reuses_parent_and_preserves_acceptance(criterion, parent_scores, child_scores, accepted):
    probe = Mock()
    probe.run.return_value = report("child", scores=child_scores)
    ctx = FilterContext(
        call_id="a",
        probe=probe,
        inputs=dict(candidate_values={"prompt": "new"}, reference_values=[{"prompt": "old"}]),
        config=dict(
            primary_metric="score",
            direction="maximize",
            population=json.dumps(dict(acceptance_criterion=criterion)),
        ),
    )
    decision = GEPAMinibatchGuard().check(
        ScopeView("parent", {}),
        ScopeView("child", {}),
        (),
        report("parent", scores=parent_scores),
        ctx,
    )
    assert decision.accepted is accepted
    assert "Train minibatch gain=" in decision.reason
    probe.run.assert_called_once_with("child", ("t0", "t1"))


@pytest.mark.parametrize("failure", ["snapshot", "conditions", "budget"])
def test_probe_failure_cannot_become_low_gain_rejection(failure):
    probe = Mock()
    child = report("child")
    expected = InvalidEvaluationResult
    reason = "Invalid Train probe association or coverage"
    if failure == "snapshot":
        # A valid report for the wrong snapshot still violates the association.
        child = report("foreign")
    elif failure == "conditions":
        child["conditions"]["seed"] = 99
        reason = "Incomparable Train probe conditions"
    else:
        expected = BudgetExhausted
        reason = "budget_exhausted"
        probe.run.side_effect = BudgetExhausted(reason)
    probe.run.return_value = child
    ctx = FilterContext(
        call_id="a",
        probe=probe,
        inputs=dict(candidate_values={"prompt": "new"}, reference_values=[{"prompt": "old"}]),
        config=dict(
            primary_metric="score",
            direction="maximize",
            population=json.dumps(dict(acceptance_criterion="strict_improvement")),
        ),
    )
    with pytest.raises(expected, match=reason):
        GEPAMinibatchGuard().check(ScopeView("parent", {}), ScopeView("child", {}), (), report(), ctx)
