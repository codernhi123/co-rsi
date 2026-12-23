# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prioritize measured Train failures while reserving seeded exploration."""

import math
import random

from corsi.contracts.interfaces import RolloutOperator
from corsi.contracts.models import RolloutPlan
from corsi.orchestration.operator.shared.score_interpretation import direction, finite, fraction
from corsi.substrate.configuration import fields, integer, number


class CachedFailureSampler(RolloutOperator):
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(config, {}, ("sample_size", "exploration_fraction", "success_threshold"))
        cls(**result)
        return result

    def __init__(self, sample_size, exploration_fraction, success_threshold):
        self.sample_size = integer(sample_size, "sample_size", 1)
        self.exploration_fraction = fraction(exploration_fraction, "exploration_fraction")
        self.success_threshold = number(success_threshold, "success_threshold", -math.inf)

    def plan_rollout(self, parent, train_tasks, cached_results, ctx):
        ids = [task.task_id for task in train_tasks]
        if not ids:
            raise ValueError("Train tasks must not be empty")
        rng = random.Random(ctx.config.get("seed", 0))
        count = min(self.sample_size, len(ids))
        evidence = {}
        metric = ctx.config.get("primary_metric")
        for cached in cached_results:
            if cached.snapshot_id != parent.snapshot_id:
                continue
            latest = {}
            for item in cached.report.get("items", ()):
                # Infrastructure failures do not establish candidate capability.
                if item["status"] != "graded":
                    continue
                failed = (
                    direction(ctx) * finite(item["scores"].get(metric), metric)
                    < direction(ctx) * self.success_threshold
                )
                elapsed = sum(
                    max(0, call.get("elapsed", 0)) for call in item.get("calls", ()) if call.get("stage") == "execute"
                )
                old = latest.get(item["task_id"], (False, 0))
                latest[item["task_id"]] = (old[0] or failed, max(old[1], elapsed))
            evidence.update(latest)
        if evidence:
            focused = max(0, count - math.ceil(count * self.exploration_fraction))

            def rank(task):
                failed, elapsed = evidence.get(task, (False, 0))
                return -failed, -elapsed, task

            ranked = sorted((task for task in ids if task in evidence), key=rank)
            selected = ranked[:focused]
            selected += rng.sample([task for task in ids if task not in selected], count - len(selected))
        else:
            selected = rng.sample(ids, count)
        batch = tuple(task for task in ids if task in selected)
        for cached in reversed(cached_results):
            if cached.snapshot_id == parent.snapshot_id and set(cached.task_ids) == set(batch):
                return RolloutPlan(batch, cached.result_id)
        return RolloutPlan(batch)
