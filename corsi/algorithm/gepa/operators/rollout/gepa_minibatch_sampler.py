# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Epoch/minibatch scheduling extending the full-or-random sampler contract."""

import json
import random
from collections import Counter

from corsi.contracts.models import RolloutPlan
from corsi.orchestration.operator.rollout.full_or_random_sampler import FullOrRandomSampler
from corsi.substrate.configuration import fields, integer


class GEPAMinibatchSampler(FullOrRandomSampler):
    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(config, {"minibatch_size": 3, "seed": None})
        integer(result["minibatch_size"], "minibatch_size", 1)
        if result["seed"] is not None:
            integer(result["seed"], "seed")
        return result

    def __init__(self, minibatch_size: int = 3, seed: int | None = None):
        super().__init__()
        integer(minibatch_size, "minibatch_size", 1)
        if seed is not None:
            integer(seed, "seed")
        self.minibatch_size = minibatch_size
        self.seed = seed

    def plan_rollout(self, parent, train_tasks, cached_results, ctx):
        count = len(train_tasks)
        if count == 0:
            raise ValueError("Train set is empty")
        raw_population = ctx.config.get("population")
        if raw_population is not None:
            config = json.loads(raw_population)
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
                        index = min(available, key=lambda i: (counts[i], position.get(i, 0)))
                        indices.append(index)
                        available.remove(index)
                        counts[index] += 1
                for start in range(0, len(indices), size):
                    if step == target:
                        return RolloutPlan(
                            tuple(train_tasks[i].task_id for i in indices[start:start + size])
                        )
                    step += 1

        size = min(self.minibatch_size, count)
        seed = self.seed if self.seed is not None else ctx.config.get("seed", 0)
        step = int(ctx.config.get("component_step", ctx.config.get("step", 0)))
        task_ids = [task.task_id for task in train_tasks]

        scores_by_task = None
        parent_id = getattr(parent, "snapshot_id", None)
        state = getattr(ctx, "state", None)
        if state is not None and parent_id:
            try:
                record = state.record(parent_id)
            except KeyError:
                record = None
            if record is not None and getattr(record, "train_task_scores", None):
                scores_by_task = dict(record.train_task_scores)

        direction = str(ctx.config.get("direction", "maximize"))
        rng = random.Random(int(seed) + step)
        shuffled_ids = list(task_ids)
        rng.shuffle(shuffled_ids)
        if scores_by_task:
            tie_order = {tid: idx for idx, tid in enumerate(shuffled_ids)}

            def _difficulty_key(tid):
                score = scores_by_task.get(tid)
                if score is None:
                    return (1, 0.0, tie_order[tid])
                hard_score = -float(score) if direction == "minimize" else float(score)
                return (0, hard_score, tie_order[tid])

            picked = sorted(task_ids, key=_difficulty_key)[:size]
            return RolloutPlan(tuple(picked))

        return RolloutPlan(tuple(shuffled_ids[:size]))
