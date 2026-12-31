# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Held-out top-K selection and weighted paired gain ranking (upstream ``ingredient/held_out.py``)."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import NamedTuple

from .measurement import Tally
from .tree import Node


@dataclass(frozen=True, slots=True)
class RankedContender:
    """Weighted paired-gain standing of one entrant relative to seed."""

    node_id: str
    snapshot_id: str
    training_score: float
    held_out_score: float | None
    training_gain: float
    held_out_gain: float
    weighted_gain: float
    n_train: int
    n_held_out: int


def mean_pass_rate(tallies: Mapping[str, Tally]) -> float:
    rates = [item.rate for item in tallies.values() if item.measured > 0]
    return sum(rates) / len(rates) if rates else 0.0


def node_tallies(node: Node) -> dict[str, Tally]:
    return {task: ev.effective.tally for task, ev in node.evidence.items()}


def finalists(seed: Node, live_nodes: Sequence[Node], top_k: int) -> tuple[Node, ...]:
    """Return seed followed by the top-K other live nodes sorted by pass-set size then id."""
    if type(top_k) is not int or top_k < 0:
        raise ValueError("top_k must be a nonnegative integer")
    contenders = [node for node in live_nodes if node.node_id != seed.node_id and not node.dead]
    contenders.sort(key=lambda item: (-len(item.passed_tasks), item.node_id))
    return (seed, *contenders[:top_k])


def paired_gain(seed_tallies: Mapping[str, Tally], node_tallies_map: Mapping[str, Tally]) -> tuple[float, int]:
    """Mean (node_rate - seed_rate) over tasks measured by both, and task count."""
    shared = []
    for task_id, tally in node_tallies_map.items():
        base = seed_tallies.get(task_id)
        if tally.measured > 0 and base is not None and base.measured > 0:
            shared.append(task_id)
    if not shared:
        return 0.0, 0
    total = 0.0
    for task_id in shared:
        total += node_tallies_map.get(task_id).rate - seed_tallies.get(task_id).rate
    return total / len(shared), len(shared)


class _ContenderSortKey(NamedTuple):
    missing_held_out: int
    neg_weighted_gain: float
    neg_held_out_gain: float
    is_seed: int
    node_id: str


def rank_finalists(
    seed: Node,
    contenders: Sequence[Node],
    held_out_tallies: Mapping[str, Mapping[str, Tally]],
    *,
    training_weight: float = 0.25,
) -> tuple[RankedContender, ...]:
    """Rank seed + contenders by weighted paired gain; ties favor larger held-out gain, then seed, then id."""
    if isinstance(training_weight, bool) or not math.isfinite(training_weight) or training_weight < 0:
        raise ValueError("training_weight must be finite and nonnegative")
    seed_train = node_tallies(seed)
    seed_held = held_out_tallies.get(seed.node_id, {})
    seed_has_held = any(item.measured > 0 for item in seed_held.values())
    deduped = {item.node_id: item for item in contenders if item.node_id != seed.node_id}
    entrants = [seed, *sorted(deduped.values(), key=lambda item: item.node_id)]
    ranked: list[RankedContender] = []
    for node in entrants:
        train_map = node_tallies(node)
        held_map = held_out_tallies.get(node.node_id, {})
        has_held = any(item.measured > 0 for item in held_map.values())
        delta_train, n_train = paired_gain(seed_train, train_map)
        delta_held, n_held = paired_gain(seed_held, held_map)
        denom = training_weight * n_train + n_held
        if node.node_id == seed.node_id:
            weighted = 0.0
        elif seed_has_held and n_held == 0:
            weighted = 0.0
        elif not seed_has_held and denom == 0.0:
            weighted = delta_train if n_train else 0.0
        else:
            weighted = (training_weight * n_train * delta_train + n_held * delta_held) / denom if denom else 0.0
        ranked.append(
            RankedContender(
                node_id=node.node_id,
                snapshot_id=node.snapshot_id,
                training_score=mean_pass_rate(train_map),
                held_out_score=mean_pass_rate(held_map) if has_held else None,
                training_gain=delta_train,
                held_out_gain=delta_held,
                weighted_gain=weighted,
                n_train=n_train,
                n_held_out=n_held,
            )
        )

    def _sort_key(item: RankedContender) -> _ContenderSortKey:
        is_seed = 0 if item.node_id == seed.node_id else 1
        missing_held_out = 1 if (seed_has_held and item.node_id != seed.node_id and item.n_held_out == 0) else 0
        return _ContenderSortKey(
            missing_held_out=missing_held_out,
            neg_weighted_gain=-item.weighted_gain,
            neg_held_out_gain=-item.held_out_gain,
            is_seed=is_seed,
            node_id=item.node_id,
        )

    ranked.sort(key=_sort_key)
    return tuple(ranked)
