# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""WRS node priority and decaying focus-task sampling (upstream ``ingredient/wrs.py`` & ``tree.py``)."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from random import Random

_MIN_FOCUS_WEIGHT = 1e-300


@dataclass(frozen=True, slots=True)
class SamplingRules:
    """WRS priority and focus-task sampling hyperparameters."""

    promise: float = 0.0
    climb: float = 0.5
    child_table: tuple[float, ...] = (0.2, 0.0, 1.0)
    in_progress_weight: float = 1.0
    child_power: float = 2.0
    depth_reach: float = 2.0
    depth_power: float = 1.0
    failed_limit: float = 8.0
    failed_power: float = 4.0
    focus_split: float = 3.0
    max_focus_tasks: int = 5
    random_seed: int = 0

    def __post_init__(self) -> None:
        if isinstance(self.child_table, (str, bytes)) or not isinstance(self.child_table, Sequence):
            raise ValueError("child_table must be a sequence of nonnegative finite penalties")
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in self.child_table):
            raise ValueError("child_table entries must be finite nonnegative numbers")
        table = tuple(float(v) for v in self.child_table)
        object.__setattr__(self, "child_table", table)

        def _is_num(val: object) -> bool:
            return isinstance(val, (int, float)) and not isinstance(val, bool)

        if not (_is_num(self.promise) and math.isfinite(self.promise) and self.promise >= 0):
            raise ValueError("promise must be a nonnegative finite number")
        if not (_is_num(self.climb) and math.isfinite(self.climb) and 0 < self.climb <= 1):
            raise ValueError("climb must be in (0, 1]")
        if len(table) < 2 or any(not math.isfinite(v) or v < 0 for v in table):
            raise ValueError("child_table must hold at least two nonnegative finite penalties")
        if not (
            _is_num(self.in_progress_weight)
            and math.isfinite(self.in_progress_weight)
            and 0 <= self.in_progress_weight <= 1
        ):
            raise ValueError("in_progress_weight must be in [0, 1]")
        if not (_is_num(self.child_power) and math.isfinite(self.child_power) and self.child_power >= 0):
            raise ValueError("child_power must be nonnegative")
        if not (_is_num(self.depth_reach) and math.isfinite(self.depth_reach) and self.depth_reach >= 1):
            raise ValueError("depth_reach must be at least 1")
        if not (_is_num(self.depth_power) and math.isfinite(self.depth_power) and self.depth_power > 0):
            raise ValueError("depth_power must be positive")
        if not (_is_num(self.failed_limit) and math.isfinite(self.failed_limit) and self.failed_limit > 0):
            raise ValueError("failed_limit must be positive")
        if not (_is_num(self.failed_power) and math.isfinite(self.failed_power) and self.failed_power > 0):
            raise ValueError("failed_power must be positive")
        if not (_is_num(self.focus_split) and math.isfinite(self.focus_split) and self.focus_split >= 1):
            raise ValueError("focus_split must be at least 1")
        if type(self.max_focus_tasks) is not int or self.max_focus_tasks < 1:
            raise ValueError("max_focus_tasks must be an integer >= 1")
        if type(self.random_seed) is not int:
            raise ValueError("random_seed must be an integer")

    def child_penalty(self, effective_children: float) -> float:
        if effective_children < 0:
            raise ValueError("effective_children must be nonnegative")
        last = len(self.child_table) - 1
        if effective_children >= last:
            return self.child_table[last] * (effective_children / last) ** self.child_power
        low = math.floor(effective_children)
        span = self.child_table[low + 1] - self.child_table[low]
        return self.child_table[low] + span * (effective_children - low)

    def failed_penalty(self, failed_draws: int) -> float:
        try:
            return (failed_draws / self.failed_limit) ** self.failed_power
        except OverflowError:
            return math.inf


@dataclass(frozen=True, slots=True)
class NodeStanding:
    """Inputs read by the WRS priority formula for one live node."""

    node_id: str
    pass_rate: float
    unique: float
    climbed: bool
    live_children: int
    in_progress: int
    derived_depth: int
    failed_draws: int


def priorities(
    standings: Sequence[NodeStanding],
    *,
    seed_pass_rate: float,
    rules: SamplingRules,
) -> dict[str, float]:
    """Compute WRS sampling weight for every live node."""
    if not standings:
        return {}
    if not (math.isfinite(seed_pass_rate) and seed_pass_rate > 0.0):
        raise ValueError("seed_pass_rate must be finite and positive")
    weight_q = rules.in_progress_weight
    child_counts = {item.node_id: item.live_children + weight_q * item.in_progress for item in standings}
    min_children = min(child_counts.values())
    tallest = max(1, max(item.derived_depth for item in standings))
    result: dict[str, float] = {}
    for item in standings:
        climb_factor = rules.climb if item.climbed else 1.0
        quality = ((max(0.0, item.pass_rate) / seed_pass_rate) * (1.0 + item.unique) * climb_factor) ** rules.promise
        depth_offset = max(0, item.derived_depth - 1)
        depth = 1.0 - (depth_offset / (rules.depth_reach * tallest)) ** rules.depth_power
        budget = max(0.0, quality * depth)
        effective_children = child_counts.get(item.node_id, 0.0) - min_children
        penalty = rules.child_penalty(effective_children) + rules.failed_penalty(item.failed_draws)
        result[item.node_id] = max(0.0, budget - math.sqrt(budget) * penalty)
    return result


def sample_focus(
    failed_tasks: Sequence[str],
    picks: Mapping[str, int],
    rules: SamplingRules,
    rng: Random,
) -> tuple[str, ...]:
    """Sample focus tasks without replacement using 10x weight decay per prior pick."""
    if not failed_tasks:
        return ()
    size = min(math.ceil(len(failed_tasks) / Fraction(str(rules.focus_split))), rules.max_focus_tasks)
    counts = [picks.get(task_id, 0) for task_id in failed_tasks]
    least = min(counts)
    pool = list(failed_tasks)
    weights = [max(10.0 ** (least - count), _MIN_FOCUS_WEIGHT) for count in counts]
    chosen_indices: list[int] = []
    available = list(range(len(pool)))
    for _ in range(size):
        total = sum(weights[idx] for idx in available)
        threshold = rng.random() * total
        running = 0.0
        picked_pos = len(available) - 1
        for pos, idx in enumerate(available):
            running += weights[idx]
            if running >= threshold:
                picked_pos = pos
                break
        chosen_indices.append(available.pop(picked_pos))
    chosen_indices.sort()
    return tuple(pool[idx] for idx in chosen_indices)
