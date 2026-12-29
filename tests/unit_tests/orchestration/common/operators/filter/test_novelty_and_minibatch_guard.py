# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import dataclasses
from types import SimpleNamespace

import pytest

from corsi.contracts.models import FileChange, OperatorContext, ScopeView
from corsi.contracts.validation import InvalidEvaluationResult
from corsi.orchestration.operator.filter.novelty_and_minibatch_guard import NoveltyAndMinibatchGuard
from corsi.substrate.storage.change_summary import summarize_change
from tests.support.rollout_report import report

PARENT = ScopeView("parent", {"main.py": b"x = 1\n"})
CHILD = ScopeView("child", {"main.py": b"x = 2\n"})
DIFF = (FileChange("main.py", "modified"),)
CONFIG = dict(primary_metric="score", direction="maximize", seed=1)


pytestmark = pytest.mark.unit


def _child_report(snapshot="child"):
    value = report(snapshot, scores=(1, 1))
    return value


def test_same_parent_and_conditions_dedup_before_minibatch():
    rollout = report()
    history = summarize_change(PARENT, CHILD, DIFF, rollout["conditions"])
    ctx = OperatorContext(
        call_id="a",
        config=CONFIG,
        state=SimpleNamespace(seen_diff_fingerprints=lambda: {history.fingerprint}),
    )
    guard = NoveltyAndMinibatchGuard(1, 2, 0, True)
    assert not guard.check(PARENT, CHILD, DIFF, rollout, ctx, candidate_report=_child_report()).accepted
    unseen_ctx = dataclasses.replace(ctx, state=SimpleNamespace(seen_diff_fingerprints=lambda: set()))
    assert guard.check(PARENT, CHILD, DIFF, rollout, unseen_ctx, candidate_report=_child_report()).accepted


def test_similarity_and_minibatch_facility_failures_are_distinct():
    from corsi.contracts.models import CandidateRecord, FilterInput, UnifiedDiff

    rollout = report()
    prior_rec = CandidateRecord(
        snapshot_id="prior",
        base_snapshot_id="parent",
        origin_parent_id="parent",
        step_key="s0",
        tier="retained",
        outcome="retained",
        diff_fingerprint="different",
    )

    class _State:
        def __init__(self, records):
            self._records = records

        def records(self, *, tiers=(), origin_parent_id=None):
            del tiers, origin_parent_id
            return self._records

        @staticmethod
        def view(snapshot_id):
            assert snapshot_id == "prior"
            return CHILD

        @staticmethod
        def diff(snapshot_id, against=None):
            assert snapshot_id == "prior" and against == "parent"
            return UnifiedDiff(base_snapshot_id="parent", target_snapshot_id="prior", files=DIFF, patch="")

    req = FilterInput(
        parent=PARENT,
        candidate=CHILD,
        diff=UnifiedDiff(base_snapshot_id="parent", target_snapshot_id="child", files=DIFF, patch=""),
        rollout=rollout,
        candidate_report=_child_report(),
    )
    ctx = OperatorContext(
        call_id="a",
        config=CONFIG,
        state=_State((prior_rec,)),
    )
    assert not NoveltyAndMinibatchGuard(0.8, 2, 0, False).run(req, ctx).accepted
    bad_report = _child_report(snapshot="wrong")
    with pytest.raises((ValueError, InvalidEvaluationResult)):
        NoveltyAndMinibatchGuard(1, 2, 0, False).run(
            dataclasses.replace(req, candidate_report=bad_report),
            dataclasses.replace(ctx, state=_State(())),
        )


def test_syntax_check_rejects_without_candidate_report():
    invalid = ScopeView("child", {"main.py": b"def invalid(:"})
    decision = NoveltyAndMinibatchGuard(1, 2, 0, True).check(
        PARENT, invalid, DIFF, report(), OperatorContext(call_id="a", config=CONFIG)
    )
    assert not decision.accepted


def test_run_rejects_repeated_already_processed_snapshot_of_same_parent():
    from corsi.contracts.models import CandidateRecord, DecisionSummary, FilterInput, UnifiedDiff

    class _State:
        def __init__(self, records):
            self._records = records

        def records(self, *, tiers=(), origin_parent_id=None):
            del tiers, origin_parent_id
            return self._records

    retained_rec = CandidateRecord(
        snapshot_id="child",
        base_snapshot_id="parent",
        origin_parent_id="parent",
        step_key="s0",
        tier="retained",
        outcome="retained",
        diff_fingerprint="fp-child",
    )
    rejected_rec = CandidateRecord(
        snapshot_id="child",
        base_snapshot_id="parent",
        origin_parent_id="parent",
        step_key="s0",
        tier="scratch",
        outcome="rejected_by_filter",
        filter_trail=(DecisionSummary("guard", False, "reject", "old"),),
    )
    in_progress_rec = CandidateRecord(
        snapshot_id="child",
        base_snapshot_id="parent",
        origin_parent_id="parent",
        step_key="s0",
        tier="scratch",
        outcome="in_progress",
    )
    req = FilterInput(
        parent=PARENT,
        candidate=CHILD,
        diff=UnifiedDiff(base_snapshot_id="parent", target_snapshot_id="child", files=DIFF, patch=""),
    )
    guard = NoveltyAndMinibatchGuard(1.0, 2, 0, True)

    res_retained = guard.run(req, OperatorContext(call_id="r1", config=CONFIG, state=_State((retained_rec,))))
    assert not res_retained.accepted and res_retained.action == "abort_proposal"

    res_rejected = guard.run(req, OperatorContext(call_id="r2", config=CONFIG, state=_State((rejected_rec,))))
    assert not res_rejected.accepted and res_rejected.action == "abort_proposal"

    res_self = guard.run(req, OperatorContext(call_id="r3", config=CONFIG, state=_State((in_progress_rec,))))
    assert res_self.accepted


def _subset_report(parent_report, task_ids, *, snapshot="child", score=1.0, cost=2):
    import copy

    items = [
        dict(
            task_id=task_id,
            repetition=0,
            snapshot_id=snapshot,
            status="graded",
            scores=dict(score=score, target_cost=cost),
            calls=[dict(stage="execute", elapsed=cost)],
            score_source="graded",
        )
        for task_id in task_ids
    ]
    cond = copy.deepcopy(parent_report["conditions"])
    cond["tasks"] = [t for t in cond["tasks"] if t[0] in set(task_ids)]
    return dict(
        run_id=parent_report["run_id"],
        evaluation_id=snapshot,
        snapshot_id=snapshot,
        split="train",
        conditions=cond,
        items=items,
        metrics=dict(
            score=sum(i["scores"]["score"] for i in items) / len(items),
            target_cost=sum(i["scores"]["target_cost"] for i in items) / len(items),
        ),
        complete=True,
        planned=len(items),
        valid=len(items),
        errors=0,
        cancelled=0,
        not_started=0,
        coverage=1,
        denominator=len(items),
        missing_policy="failure_score",
        failure_scored=0,
    )


def test_minibatch_probe_compares_against_parent_superset_subset():
    import random

    from corsi.contracts.models import FilterInput, UnifiedDiff

    # Sample one task from ["t0", "t1"]; give the sampled task parent score 0 and the other 1
    # so comparing against full parent mean (0.5) would yield 0.5 instead of 1.0.
    sampled = tuple(sorted(random.Random(CONFIG["seed"]).sample(["t0", "t1"], 1)))
    parent_scores = tuple(0.0 if f"t{i}" in sampled else 1.0 for i in range(2))
    parent_report = report("parent", scores=parent_scores)
    cand_report = _subset_report(parent_report, sampled, snapshot="child", score=1.0)
    req = FilterInput(
        parent=PARENT,
        candidate=CHILD,
        diff=UnifiedDiff(base_snapshot_id="parent", target_snapshot_id="child", files=DIFF, patch=""),
        rollout=parent_report,
        candidate_report=cand_report,
    )
    decision = NoveltyAndMinibatchGuard(1.0, 1, 1.0, False).run(req, OperatorContext(call_id="sub", config=CONFIG))
    assert decision.accepted
    assert decision.reason == "Train minibatch gain=1.0"


def test_minibatch_probe_rejects_incomparable_conditions_and_missing_candidate_task():
    import random

    from corsi.contracts.models import FilterInput, UnifiedDiff

    parent_report = report("parent", scores=(0.0, 1.0))
    sampled = tuple(sorted(random.Random(CONFIG["seed"]).sample(["t0", "t1"], 1)))
    req = FilterInput(
        parent=PARENT,
        candidate=CHILD,
        diff=UnifiedDiff(base_snapshot_id="parent", target_snapshot_id="child", files=DIFF, patch=""),
        rollout=parent_report,
    )
    guard = NoveltyAndMinibatchGuard(1.0, 1, 0.0, False)
    ctx = OperatorContext(call_id="cmp", config=CONFIG)

    bad_non_task = _subset_report(parent_report, sampled, snapshot="child", score=1.0)
    bad_non_task["conditions"]["runtime"] = "other-runtime"
    with pytest.raises(InvalidEvaluationResult, match="Incomparable Train probe conditions"):
        guard.run(dataclasses.replace(req, candidate_report=bad_non_task), ctx)

    bad_task_digest = _subset_report(parent_report, sampled, snapshot="child", score=1.0)
    bad_task_digest["conditions"]["tasks"][0][1] = "tampered-content"
    with pytest.raises(InvalidEvaluationResult, match="Incomparable Train probe conditions"):
        guard.run(dataclasses.replace(req, candidate_report=bad_task_digest), ctx)

    other_task = ("t1",) if sampled == ("t0",) else ("t0",)
    missing_cand = _subset_report(parent_report, other_task, snapshot="child", score=1.0)
    with pytest.raises(InvalidEvaluationResult, match="Invalid Train probe association or coverage"):
        guard.run(dataclasses.replace(req, candidate_report=missing_cand), ctx)
