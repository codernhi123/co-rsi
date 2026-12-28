# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated rollout cached failure and full/random sampler contracts."""

import random

import pytest

from corsi.contracts.models import CachedRollout, OperatorContext, TrainTask, VersionSummary
from corsi.orchestration.operator.rollout.cached_failure_sampler import CachedFailureSampler
from corsi.orchestration.operator.rollout.full_or_random_sampler import FullOrRandomSampler
from tests.support.rollout_report import report

pytestmark = pytest.mark.unit


def test_failure_priority_exploration_and_exact_cache_reuse():
    tasks = tuple(TrainTask(f"t{i}", "input") for i in range(3))
    ctx = OperatorContext(call_id="a", config=dict(primary_metric="score", direction="maximize", seed=4))
    parent = VersionSummary("parent")
    cached = CachedRollout("old", "parent", ("t0", "t1", "t2"), report(scores=(1, 0, 1), costs=(20, 1, 2)))
    plan = CachedFailureSampler(1, 0, 1).plan_rollout(parent, tasks, (cached,), ctx)
    assert plan.task_ids == ("t1",)
    assert plan.reuse_result_id is None
    complete = CachedFailureSampler(3, 0, 1).plan_rollout(
        parent,
        tasks,
        (cached, CachedRollout("latest", "parent", cached.task_ids, cached.report)),
        ctx,
    )
    assert complete.reuse_result_id == "latest"
    sampler = CachedFailureSampler(2, 1, 1)
    assert sampler.plan_rollout(parent, tasks, (), ctx) == sampler.plan_rollout(parent, tasks, (), ctx)
    assert len(sampler.plan_rollout(parent, tasks, (cached,), ctx).task_ids) == 2


def test_sampler_is_local_deterministic_and_bounded():
    tasks = tuple(TrainTask(str(n), "") for n in range(10))
    ctx = OperatorContext(call_id="a", config=dict(seed=42))
    full = FullOrRandomSampler().plan_rollout(None, tasks, (), ctx)
    assert full.task_ids == tuple(str(n) for n in range(10)) and full.reuse_result_id is None
    state = random.getstate()
    first = FullOrRandomSampler(4).plan_rollout(None, tasks, (), ctx)
    assert len(first.task_ids) == len(set(first.task_ids)) == 4
    assert random.getstate() == state
    assert FullOrRandomSampler(4).plan_rollout(None, tasks, (), ctx) == first
    assert FullOrRandomSampler(100).plan_rollout(None, tasks, (), ctx) == full
    with pytest.raises(ValueError):
        FullOrRandomSampler().plan_rollout(None, (), (), ctx)


@pytest.mark.parametrize("value", [0, -1, True, 1.5])
def test_sampler_rejects_invalid_sample_sizes(value):
    with pytest.raises(ValueError):
        FullOrRandomSampler(value)


def test_sampler_reuses_only_the_same_parent_and_exact_requested_members():
    tasks = tuple(TrainTask(str(n), "") for n in range(3))
    ctx = OperatorContext(call_id="a", config=dict(seed=42))
    parent = VersionSummary("parent")
    cache = (
        CachedRollout("full", "parent", ("0", "1", "2")),
        CachedRollout("partial", "parent", ("0",)),
        CachedRollout("other", "other-parent", ("0", "1", "2")),
    )
    result = FullOrRandomSampler().plan_rollout(parent, tasks, cache, ctx)
    assert result.reuse_result_id == "full"
    assert FullOrRandomSampler().plan_rollout(parent, tasks, cache[1:], ctx).reuse_result_id is None
