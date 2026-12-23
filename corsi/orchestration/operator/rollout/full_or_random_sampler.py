# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Attempt-seeded sampling independent of process-global random state."""

import random

from corsi.contracts.interfaces import RolloutOperator
from corsi.contracts.models import RolloutPlan
from corsi.contracts.validation import OperatorConfigurationError


class FullOrRandomSampler(RolloutOperator):
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        from corsi.substrate.configuration import fields, integer

        result = fields(config, {"sample_size": None})
        if result["sample_size"] is not None:
            integer(result["sample_size"], "sample_size", 1)
        return result

    def __init__(self, sample_size=None):
        if sample_size is not None and (type(sample_size) is not int or sample_size <= 0):
            raise OperatorConfigurationError("sample_size must be a positive integer")
        self.sample_size = sample_size

    def plan_rollout(self, parent, train_tasks, cached_results, ctx):
        ids = tuple(task.task_id for task in train_tasks)
        if not ids:
            raise OperatorConfigurationError("Train set is empty")
        if self.sample_size is not None and self.sample_size < len(ids):
            chosen = set(random.Random(ctx.config["seed"]).sample(range(len(ids)), self.sample_size))
            ids = tuple(task for index, task in enumerate(ids) if index in chosen)
        for cached in reversed(cached_results):
            if cached.snapshot_id == parent.snapshot_id and set(cached.task_ids) == set(ids):
                return RolloutPlan(ids, cached.result_id)
        return RolloutPlan(ids)
