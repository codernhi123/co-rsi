# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Epoch sampling exhausts each training task once per epoch."""

import random

import pytest

from corsi.contracts.models import OperatorContext, TrainTask
from corsi.orchestration.operator.rollout.epoch_batch import EpochBatchSampler


@pytest.mark.parametrize("size,batch", [(30, 8), (9, 1)])
def test_epochs_cover_every_train_task_once_with_tail_and_resume(size, batch):
    tasks = tuple(TrainTask(str(n), "") for n in range(size))
    sampler = EpochBatchSampler(batch_size=batch, num_epochs=2, seed=42)
    batches = (size + batch - 1) // batch
    state = random.getstate()
    for epoch in range(2):
        collected = []
        for i in range(batches):
            ctx = OperatorContext(call_id=f"attempt-{epoch * batches + i}")
            plan = sampler.plan_rollout(None, tasks, (), ctx)
            assert plan.reuse_result_id is None
            assert sampler.plan_rollout(None, tasks, (), ctx) == plan
            assert len(plan.task_ids) <= batch
            collected.extend(plan.task_ids)
        expected = [t.task_id for t in tasks]
        random.Random(42 + epoch).shuffle(expected)
        assert collected == expected and len(set(collected)) == size
    assert random.getstate() == state
    with pytest.raises(ValueError, match="exceeds"):
        sampler.plan_rollout(None, tasks, (), OperatorContext(call_id=f"attempt-{2 * batches}"))


@pytest.mark.parametrize("revised_limit", [2, 3])
def test_hotfix_epoch_extension_requires_a_genuinely_higher_limit(tmp_path, revised_limit):
    from types import SimpleNamespace

    from corsi.kernel.hotfix import RoundConfiguration

    kernel = SimpleNamespace(
        config=dict(max_attempts=2), operators={}, model=None, archive=SimpleNamespace(directory=tmp_path)
    )
    control = RoundConfiguration(kernel)
    control.attempt_limit_override = revised_limit
    context = control.context("rollout", OperatorContext(call_id="attempt-2"))
    assert ("run_max_attempts" in context.config) is (revised_limit == 3)
    sampler = EpochBatchSampler(batch_size=1, num_epochs=1, seed=42)
    tasks = (TrainTask("a", ""), TrainTask("b", ""))
    if revised_limit == 3:
        assert sampler.plan_rollout(None, tasks, (), context).task_ids
    else:
        with pytest.raises(ValueError, match="exceeds"):
            sampler.plan_rollout(None, tasks, (), context)


def test_epoch_limit_field_alone_does_not_disable_validation():
    revised_limit = "3"
    sampler = EpochBatchSampler(batch_size=1, num_epochs=1, seed=42)
    context = OperatorContext(call_id="attempt-2", config=dict(run_max_attempts=revised_limit))
    with pytest.raises(ValueError, match="exceeds"):
        sampler.plan_rollout(None, (TrainTask("a", ""), TrainTask("b", "")), (), context)
