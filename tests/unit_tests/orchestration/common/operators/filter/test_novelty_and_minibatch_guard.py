# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import dataclasses

import pytest

from corsi.contracts.interfaces import FilterContext
from corsi.contracts.models import FileChange, ScopeView
from corsi.contracts.validation import InvalidEvaluationResult
from corsi.orchestration.operator.filter.novelty_and_minibatch_guard import NoveltyAndMinibatchGuard
from corsi.substrate.storage.change_summary import summarize_change
from tests.support.rollout_report import report

PARENT = ScopeView("parent", {"main.py": b"x = 1\n"})
CHILD = ScopeView("child", {"main.py": b"x = 2\n"})
DIFF = (FileChange("main.py", "modified"),)
CONFIG = dict(primary_metric="score", direction="maximize", seed=1)


pytestmark = pytest.mark.unit


class Probe:
    def __init__(self, bad=False):
        self.calls = []
        self.bad = bad

    def run(self, snapshot, tasks):
        self.calls.append((snapshot, tasks))
        value = report(snapshot, scores=(1, 1) if snapshot == "child" else (1, 0))
        if self.bad:
            value["snapshot_id"] = "wrong"
        return value


def test_same_parent_and_conditions_dedup_before_probe():
    rollout = report()
    history = summarize_change(PARENT, CHILD, DIFF, rollout["conditions"])
    probe = Probe()
    ctx = FilterContext(call_id="a", config=CONFIG, history=(history,), probe=probe)
    guard = NoveltyAndMinibatchGuard(1, 2, 0, True)
    assert not guard.check(PARENT, CHILD, DIFF, rollout, ctx).accepted
    assert probe.calls == []
    for changed in (
        dataclasses.replace(history, parent_id="other"),
        dataclasses.replace(history, conditions_id="other"),
    ):
        probe.calls.clear()
        assert guard.check(PARENT, CHILD, DIFF, rollout, dataclasses.replace(ctx, history=(changed,))).accepted
        assert probe.calls == [("parent", ("t0", "t1")), ("child", ("t0", "t1"))]


def test_similarity_and_probe_facility_failures_are_distinct():
    rollout = report()
    old = summarize_change(PARENT, CHILD, DIFF, rollout["conditions"])
    history = dataclasses.replace(old, fingerprint="different")
    ctx = FilterContext(call_id="a", config=CONFIG, history=(history,), probe=Probe())
    assert not NoveltyAndMinibatchGuard(0.8, 2, 0, False).check(PARENT, CHILD, DIFF, rollout, ctx).accepted
    with pytest.raises((ValueError, InvalidEvaluationResult)):
        NoveltyAndMinibatchGuard(1, 2, 0, False).check(
            PARENT,
            CHILD,
            DIFF,
            rollout,
            dataclasses.replace(ctx, history=(), probe=Probe(bad=True)),
        )


def test_syntax_check_rejects_without_probe():
    invalid = ScopeView("child", {"main.py": b"def invalid(:"})
    probe = Probe()
    decision = NoveltyAndMinibatchGuard(1, 2, 0, True).check(
        PARENT, invalid, DIFF, report(), FilterContext(call_id="a", config=CONFIG, probe=probe)
    )
    assert not decision.accepted
    assert probe.calls == []
