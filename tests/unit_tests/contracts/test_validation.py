# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Boundary cases from S_01; these do not stand in for substrate acceptance."""

import pytest

from corsi.contracts.models import (
    CachedRollout,
    Decision,
    DiagnosisReport,
    RolloutPlan,
    Selection,
    VersionSummary,
)
from corsi.contracts.validation import (
    InvalidOperatorOutput,
    InvalidProbeRequest,
    validate_decision,
    validate_diagnosis,
    validate_optimize_result,
    validate_probe_request,
    validate_rollout_plan,
    validate_selection,
)

pytestmark = pytest.mark.unit


def test_selection_preserves_eligible_result():
    result = Selection("parent")
    assert validate_selection(result, (VersionSummary("parent", 0.5),)) is result


@pytest.mark.parametrize(
    "result",
    [None, "parent", {"parent_id": "parent"}, Selection(""), Selection(7)],
)
def test_selection_rejects_malformed_output(result):
    with pytest.raises(InvalidOperatorOutput):
        validate_selection(result, (VersionSummary("parent"),))


def test_out_of_range_parent_is_not_substituted():
    result = Selection("failed-candidate")
    with pytest.raises(InvalidOperatorOutput, match="not eligible"):
        validate_selection(result, (VersionSummary("parent"),))
    assert result.parent_id == "failed-candidate"


@pytest.mark.parametrize(
    "plan",
    [None, (("a",), False), RolloutPlan(["a"]), RolloutPlan(("a", "a")), RolloutPlan((7,))],
)
def test_rollout_rejects_invalid_structure(plan):
    with pytest.raises(InvalidOperatorOutput):
        validate_rollout_plan(plan, parent_id="parent", train_task_ids=("a",))


def test_illegal_rollout_tasks_are_not_silently_filtered():
    plan = RolloutPlan(("a", "gate-task"))
    with pytest.raises(InvalidOperatorOutput, match="outside"):
        validate_rollout_plan(plan, parent_id="parent", train_task_ids=("a",))
    assert plan.task_ids == ("a", "gate-task")


def test_rollout_allows_fresh_tasks_and_available_parent_cache():
    fresh = RolloutPlan(("a",))
    assert validate_rollout_plan(fresh, parent_id="parent", train_task_ids=("a",)) is fresh
    reuse = RolloutPlan(("a", "b"), "cache")
    assert (
        validate_rollout_plan(
            reuse,
            parent_id="parent",
            train_task_ids=("a", "b"),
            cached_results=(CachedRollout("cache", "parent", ("a", "b")),),
        )
        is reuse
    )


@pytest.mark.parametrize(
    "cache",
    [
        (),
        (CachedRollout("other", "parent", ("a",)),),
        (CachedRollout("cache", "different-parent", ("a",)),),
        (CachedRollout("cache", "parent", ("b",)),),
        (CachedRollout("cache", "parent", ("a",)),) * 2,
    ],
)
def test_reuse_requires_unique_available_result_for_parent_and_tasks(cache):
    with pytest.raises(InvalidOperatorOutput):
        validate_rollout_plan(
            RolloutPlan(("a",), "cache"),
            parent_id="parent",
            train_task_ids=("a",),
            cached_results=cache,
        )


@pytest.mark.parametrize("reference", ["", False, []])
def test_invalid_reuse_reference(reference):
    with pytest.raises(InvalidOperatorOutput):
        validate_rollout_plan(RolloutPlan(("a",), reference), parent_id="parent", train_task_ids=("a",))


@pytest.mark.parametrize(
    "result",
    [None, "diagnosis", DiagnosisReport("other", "reason"), DiagnosisReport("parent", "  ")],
)
def test_diagnosis_rejects_wrong_parent_or_missing_report(result):
    with pytest.raises(InvalidOperatorOutput):
        validate_diagnosis(result, parent_id="parent")


def test_diagnosis_and_mutation_return_contracts():
    report = DiagnosisReport("parent", "The inner loop is redundant.")
    assert validate_diagnosis(report, parent_id="parent") is report
    assert report.plan is None
    planned = DiagnosisReport("parent", "reason", plan="Update the loop")
    assert validate_diagnosis(planned, parent_id="parent") is planned
    with pytest.raises(InvalidOperatorOutput, match="plan"):
        validate_diagnosis(DiagnosisReport("parent", "reason", plan={}), parent_id="parent")
    assert validate_optimize_result(None) is None


@pytest.mark.parametrize("result", [[], ["operator.py"], False, {"changed": []}])
def test_optimize_does_not_return_a_self_reported_change_list(result):
    with pytest.raises(InvalidOperatorOutput):
        validate_optimize_result(result)


@pytest.mark.parametrize(
    "result",
    [None, True, (True, "ok"), Decision(1, "ok"), Decision("false", "no"), Decision(False, " ")],
)
def test_decisions_fail_closed(result):
    with pytest.raises(InvalidOperatorOutput):
        validate_decision(result)


@pytest.mark.parametrize("accepted", [False, True])
def test_strategy_rejection_is_a_valid_decision(accepted):
    result = Decision(accepted, "score comparison")
    assert validate_decision(result) is result


@pytest.mark.parametrize(
    ("snapshot_id", "task_ids"),
    [
        ("other", ("a",)),
        ("parent", ("test",)),
        ("parent", ("a", "a")),
        ("parent", ["a"]),
    ],
)
def test_probe_requests_cannot_expand_the_granted_scope(snapshot_id, task_ids):
    with pytest.raises(InvalidProbeRequest):
        validate_probe_request(
            snapshot_id,
            task_ids,
            allowed_snapshot_ids=("parent", "candidate"),
            train_task_ids=("a",),
        )


def test_probe_request_allows_only_granted_versions_and_tasks():
    validate_probe_request("candidate", ("a",), allowed_snapshot_ids=("parent", "candidate"), train_task_ids=("a",))


def test_cache_subset_cannot_reuse_whole_report():
    with pytest.raises(InvalidOperatorOutput):
        validate_rollout_plan(
            RolloutPlan(("a",), "cache"),
            parent_id="parent",
            train_task_ids=("a", "b"),
            cached_results=(CachedRollout("cache", "parent", ("a", "b")),),
        )
