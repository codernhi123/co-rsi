# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""GEPA screening compares parent rollout and candidate minibatch report without ctx.probe."""

import json
from types import SimpleNamespace

import pytest

from corsi.algorithm.gepa.operators.filter.gepa_minibatch_guard import GEPAMinibatchGuard
from corsi.contracts.models import FileState, OperatorContext, ScopeSpec, ScopeView
from corsi.contracts.validation import InvalidEvaluationResult
from corsi.orchestration.capabilities import build_comparison_inputs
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
    scope = ScopeGuard(ScopeSpec(editable_globs=(path,)))
    parent_view = snapshots.view(parent, scope)
    candidate_view = snapshots.view(candidate, scope)
    state_view = SimpleNamespace(view=lambda sid: snapshots.view(snapshots.load(sid), scope))
    kernel = SimpleNamespace(
        scope=scope,
        run_state=SimpleNamespace(view_for=lambda _role: state_view, records=lambda tiers=(): ()),
        journal=SimpleNamespace(get=lambda _k: None),
        operators={
            "optimize": {"config": {"optimization_object": {"kind": "instruction", "paths": [path]}}},
            "filter": {
                "module": "corsi.algorithm.gepa.operators.filter.gepa_minibatch_guard",
                "name": "GEPAMinibatchGuard",
            },
        },
    )
    comp = build_comparison_inputs(
        kernel,
        "filter",
        "filter",
        candidate_id=candidate.snapshot_id,
        parent_id=parent.snapshot_id,
        comparison_snapshot_ids=(parent.snapshot_id,),
    )
    context = OperatorContext(call_id="a")
    assert parent_view.files[path] == b"root"
    assert candidate_view.files[path] == instruction
    assert comp == dict(candidate_values={path: "root"}, reference_values=[{path: "root"}])
    decision = GEPAMinibatchGuard().check(
        parent_view,
        candidate_view,
        (),
        report(parent.snapshot_id),
        context,
        candidate_values=comp["candidate_values"],
        reference_values=tuple(comp["reference_values"]),
        candidate_report=report(candidate.snapshot_id),
    )
    assert not decision.accepted
    assert decision.reason == "duplicate_instruction"


@pytest.mark.parametrize(
    "criterion,parent_scores,child_scores,accepted",
    [
        ("strict_improvement", (1, 0), (1, 0), False),
        ("improvement_or_equal", (1, 0), (1, 0), True),
    ],
)
def test_minibatch_comparison_reuses_parent_and_preserves_acceptance(criterion, parent_scores, child_scores, accepted):
    ctx = OperatorContext(
        call_id="a",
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
        candidate_values={"prompt": "new"},
        reference_values=({"prompt": "old"},),
        candidate_report=report("child", scores=child_scores),
    )
    assert decision.accepted is accepted
    assert "Train minibatch gain=" in decision.reason


@pytest.mark.parametrize("failure", ["snapshot", "conditions"])
def test_minibatch_report_failure_cannot_become_low_gain_rejection(failure):
    child = report("child")
    reason = "Invalid Train probe association or coverage"
    if failure == "snapshot":
        child = report("foreign")
    else:
        child["conditions"]["seed"] = 99
        reason = "Incomparable Train probe conditions"
    ctx = OperatorContext(
        call_id="a",
        config=dict(
            primary_metric="score",
            direction="maximize",
            population=json.dumps(dict(acceptance_criterion="strict_improvement")),
        ),
    )
    with pytest.raises(InvalidEvaluationResult, match=reason):
        GEPAMinibatchGuard().check(
            ScopeView("parent", {}),
            ScopeView("child", {}),
            (),
            report(),
            ctx,
            candidate_values={"prompt": "new"},
            reference_values=({"prompt": "old"},),
            candidate_report=child,
        )
