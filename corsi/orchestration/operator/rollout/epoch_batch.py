# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Deterministic epoch traversal through the existing RolloutOperator contract."""

import random
import re

from corsi.contracts.interfaces import RolloutOperator
from corsi.contracts.models import RolloutPlan
from corsi.substrate.configuration import fields, integer


class EpochBatchSampler(RolloutOperator):
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(config, {"seed": None}, ("batch_size", "num_epochs"))
        integer(result["batch_size"], "batch_size", 1)
        integer(result["num_epochs"], "num_epochs", 1)
        if result["seed"] is not None:
            integer(result["seed"], "seed")
        else:
            result.pop("seed", None)
        return result

    def __init__(self, **config):
        self.config = self.normalize_config(config, base_dir=None)

    def plan_rollout(self, parent, train_tasks, cached_results, ctx):
        ids = [task.task_id for task in train_tasks]
        if not ids or len(ids) != len(set(ids)):
            raise ValueError("Epoch traversal requires nonempty distinct Train tasks")
        match = re.fullmatch(r"attempt-(\d+)(?::.+)?", ctx.call_id)
        if not match:
            raise ValueError("Epoch traversal requires Runner attempt-N identity")
        size = self.config["batch_size"]
        batches = (len(ids) + size - 1) // size
        step = ctx.config.get("component_step", int(match[1]))
        epoch, batch = divmod(step, batches)
        revised_limit = ctx.config.get("run_max_attempts")
        extended = type(revised_limit) is int and revised_limit > self.config["num_epochs"] * batches
        if epoch >= self.config["num_epochs"] and not extended:
            raise ValueError("Attempt exceeds configured training epochs")
        seed = self.config.get("seed", ctx.config.get("seed", 0))
        random.Random(seed + epoch).shuffle(ids)
        return RolloutPlan(tuple(ids[batch * size:(batch + 1) * size]))
