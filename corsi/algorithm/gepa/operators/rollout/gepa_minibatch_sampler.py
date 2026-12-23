# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Epoch/minibatch scheduling extending the full-or-random sampler contract."""

import json
import random
from collections import Counter

from corsi.contracts.models import RolloutPlan
from corsi.orchestration.operator.rollout.full_or_random_sampler import FullOrRandomSampler
from corsi.substrate.configuration import fields


class GEPAMinibatchSampler(FullOrRandomSampler):
    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(config, {})

    def __init__(self):
        super().__init__()

    @staticmethod
    def plan_rollout(parent, train_tasks, cached_results, ctx):
        config = json.loads(ctx.config["population"])
        size = min(config["reflection_minibatch_size"], len(train_tasks))
        rng, counts = random.Random(config.get("seed", ctx.config.get("seed", 0))), Counter()
        target, step = ctx.config.get("component_step", ctx.config["step"]), 0
        while True:
            indices = list(range(len(train_tasks)))
            rng.shuffle(indices)
            counts.update(indices)
            for _ in range(size - len(train_tasks) % size):
                index = counts.most_common()[-1][0]
                indices.append(index)
                counts[index] += 1
            for start in range(0, len(indices), size):
                if step == target:
                    # RolloutPlan requires unique task IDs. Preserve the
                    # upstream schedule, de-duplicating a padded repeated task.
                    return RolloutPlan(
                        tuple(dict.fromkeys(train_tasks[i].task_id for i in indices[start:start + size]))
                    )
                step += 1
