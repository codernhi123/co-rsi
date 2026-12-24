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
        count = len(train_tasks)
        size = min(config["reflection_minibatch_size"], count)
        rng, counts = random.Random(config.get("seed", ctx.config.get("seed", 0))), Counter()
        target, step = ctx.config.get("component_step", ctx.config["step"]), 0
        while True:
            indices = list(range(count))
            rng.shuffle(indices)
            counts.update(indices)
            # Pad only a partial final batch. Draw padding from tasks outside that
            # batch so each plan keeps `size` unique task IDs.
            padding = (-count) % size
            if padding:
                tail = set(indices[-(count % size):])
                position = {index: offset for offset, index in enumerate(indices)}
                available = [index for index in range(count) if index not in tail]
                for _ in range(padding):
                    index = min(available, key=lambda i: (counts[i], position[i]))
                    indices.append(index)
                    available.remove(index)
                    counts[index] += 1
            for start in range(0, len(indices), size):
                if step == target:
                    return RolloutPlan(
                        tuple(train_tasks[i].task_id for i in indices[start:start + size])
                    )
                step += 1
