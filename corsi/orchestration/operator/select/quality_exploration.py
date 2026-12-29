# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Example deterministic batch policy combining quality, gain, visits and plateau."""

import math

from corsi.contracts.models import ParentSelection
from corsi.substrate.configuration import integer


def select_parents(
    versions,
    history,
    *,
    count,
    ctx,
    quality_weight=0.4,
    gain_weight=0.2,
    exploration_weight=0.25,
    stagnation_weight=0.15,
    recent_window=5,
    min_relative_gain=0.0,
    evolution_tree=None,
):
    """Rank parents with four configurable weights and archive every component.

    Use committed child outcomes only. A completed formal evaluation, no-change
    or filter rejection counts as exploration; unknown/infrastructure outcomes
    do not. Gains use the configured metric direction. The recent mean positive
    relative gain is normalized by the pool maximum. A plateau is a consecutive
    sequence without a gain above min_relative_gain, not elapsed wall time.
    """
    integer(count, "count", 1)
    integer(recent_window, "recent_window", 1)
    weights = (quality_weight, gain_weight, exploration_weight, stagnation_weight)
    if any(type(w) not in (int, float) or not math.isfinite(w) or w < 0 for w in weights):
        raise ValueError("Selection weights must be finite, nonnegative and have positive sum")
    total_weight = sum(weights)
    if not math.isfinite(total_weight) or total_weight <= 0:
        raise ValueError("Selection weights must be finite, nonnegative and have positive sum")
    if type(min_relative_gain) not in (int, float) or not math.isfinite(min_relative_gain) or min_relative_gain < 0:
        raise ValueError("min_relative_gain must be finite and nonnegative")
    if not versions or len({v.snapshot_id for v in versions}) != len(versions):
        raise ValueError("Selection needs unique eligible versions")
    if any(type(v.val_score) not in (int, float) or not math.isfinite(v.val_score) for v in versions):
        raise ValueError("Selection requires finite formal scores")
    if len({v.conditions_id for v in versions if v.conditions_id is not None}) > 1:
        raise ValueError("Selection scores must use comparable conditions")
    direction = ctx.config.get("direction")
    if direction not in ("maximize", "minimize"):
        raise ValueError("Selection requires maximize/minimize direction")
    tree = evolution_tree
    if not isinstance(tree, dict) or not isinstance(tree.get("nodes"), list):
        raise ValueError("Selection requires the committed public evolution tree")
    metric = ctx.config.get("primary_metric") or tree.get("primary_metric")
    if not isinstance(metric, str) or not metric:
        raise ValueError("Selection requires the primary metric")
    parents = {v.snapshot_id: v for v in versions}
    outcomes = {p: [] for p in parents}
    sign = 1 if direction == "maximize" else -1
    for node in tree["nodes"]:
        parent = node.get("parent_snapshot_id")
        if parent not in parents:
            continue
        complete = []
        for evaluation in node.get("evaluations", []):
            if evaluation.get("purpose") != "val" or evaluation.get("complete") is not True:
                continue
            if evaluation.get("snapshot_id") == node.get("snapshot_id"):
                complete.append(evaluation)
        if complete:
            score = complete[-1].get("metrics", {}).get(metric)
            if type(score) not in (int, float) or not math.isfinite(score):
                raise ValueError("Complete child evaluation has no finite primary score")
            base = parents[parent].val_score
            gain = sign * (score - base) / max(abs(base), 1e-12)
            if not math.isfinite(gain):
                raise ValueError("Child relative gain is not finite")
            outcomes.setdefault(parent, []).append(gain)
        elif node.get("status") in ("no_change", "rejected_filter"):
            outcomes.setdefault(parent, []).append(0.0)
        # Failed attempts without complete score cannot distinguish an algorithm
        # failure from infrastructure failure, so they do not create a plateau.
    visits = {p: len(rows) for p, rows in outcomes.items()}
    streaks, mean_gains = {}, {}
    for p, rows in outcomes.items():
        streak = 0
        for gain in reversed(rows):
            if gain > min_relative_gain:
                break
            streak += 1
        streaks[p] = streak
        recent = rows[-recent_window:]
        qualifying = sum(max(0.0, g) if g > min_relative_gain else 0.0 for g in recent)
        mean_gains[p] = qualifying / len(recent) if recent else 0.0
    max_gain = max(mean_gains.values())
    low, high = min(v.val_score for v in versions), max(v.val_score for v in versions)

    def quality_of(score):
        if high == low:
            return 0.5
        offset = score - low if direction == "maximize" else high - score
        return offset / (high - low)

    quality = {v.snapshot_id: quality_of(v.val_score) for v in versions}
    allocated = dict.fromkeys(parents, 0)
    chosen, reasons, allocations = [], [], []

    def components(ident):
        bonus = 1 / math.sqrt(1 + visits[ident] + allocated[ident])
        gain = mean_gains[ident] / max_gain if max_gain else 0.0
        plateau = streaks[ident] / (1 + streaks[ident])
        priority = (
            quality_weight * quality[ident]
            + gain_weight * gain
            + exploration_weight * bonus
            - stagnation_weight * plateau
        ) / total_weight
        return dict(
            snapshot_id=ident,
            quality=quality[ident],
            gain=gain,
            exploration=bonus,
            stagnation=plateau,
            mean_relative_gain=mean_gains[ident],
            stagnant_attempts=streaks[ident],
            visits=visits[ident],
            allocated=allocated[ident],
            priority=priority,
        )

    initial = sorted((components(p) for p in parents), key=lambda r: (-r["priority"], r["snapshot_id"]))
    fields = ("quality", "gain", "exploration", "stagnation", "visits", "allocated", "priority")
    for slot in range(count):
        pool = [p for p in parents if not allocated[p]] if len(chosen) < len(parents) else list(parents)
        ranked = sorted((components(p) for p in pool), key=lambda r: (-r["priority"], r["snapshot_id"]))
        row = ranked[0]
        ident = row["snapshot_id"]
        chosen.append(ident)
        reasons.append("; ".join(f"{key}={row[key]:.6g}" for key in fields))
        allocations.append(dict(slot=slot, **row))
        allocated[ident] += 1
    if getattr(ctx, "record", None):
        ctx.record(
            "parent-priorities",
            dict(
                policy="quality_exploration_v1",
                tree_revision=tree.get("revision"),
                direction=direction,
                weights=dict(
                    quality=quality_weight,
                    gain=gain_weight,
                    exploration=exploration_weight,
                    stagnation=stagnation_weight,
                ),
                recent_window=recent_window,
                min_relative_gain=min_relative_gain,
                ranking=initial,
                allocations=allocations,
            ),
        )
    return ParentSelection(tuple(chosen), tuple(reasons))
