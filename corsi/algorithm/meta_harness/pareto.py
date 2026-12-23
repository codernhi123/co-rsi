# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pareto frontier and frontier summary helpers aligned with Meta-Harness."""


def is_better_score(score_a, score_b, direction="maximize"):
    """Compare two primary metric scores respecting optimization direction."""
    if direction == "minimize":
        return score_a < score_b
    return score_a > score_b


def normalized_score(score, direction="maximize"):
    """Convert a score into a higher-is-better value for dominance checks."""
    value = float(score)
    return -value if direction == "minimize" else value


def compute_pareto_frontier(entries, *, direction="maximize", mode="accuracy_cost"):
    """Compute Pareto frontier over evaluated candidates.

    Each entry is a dict containing at least:
      - snapshot_id: str
      - score: float
      - avg_cost: float (tokens or cost; lower is better)

    In ``accuracy_cost`` mode, mirrors ``benchmark.py:compute_pareto_frontier``:
    a candidate is dominated if another candidate has >= normalized score AND
    <= avg_cost with at least one strict inequality.

    In ``single`` mode, returns candidates achieving the best score (sorted by
    lowest avg_cost, then snapshot_id for determinism).
    """
    if not entries:
        return []
    if mode == "single":
        best_val = max(normalized_score(item["score"], direction) for item in entries)
        best_items = [item for item in entries if normalized_score(item["score"], direction) == best_val]
        return sorted(
            best_items,
            key=lambda item: (float(item.get("avg_cost", 0.0)), item["snapshot_id"]),
        )

    frontier = []
    for candidate in entries:
        c_score = normalized_score(candidate["score"], direction)
        c_cost = float(candidate.get("avg_cost", 0.0))
        dominated = False
        for other in entries:
            if other["snapshot_id"] == candidate["snapshot_id"]:
                continue
            o_score = normalized_score(other["score"], direction)
            o_cost = float(other.get("avg_cost", 0.0))
            not_worse = o_score >= c_score and o_cost <= c_cost
            strictly_better = o_score > c_score or o_cost < c_cost
            if not_worse and strictly_better:
                dominated = True
                break
        if not dominated:
            frontier.append(candidate)

    return sorted(
        frontier,
        key=lambda item: (
            -normalized_score(item["score"], direction),
            float(item.get("avg_cost", 0.0)),
            item["snapshot_id"],
        ),
    )


def build_frontier_document(entries, *, direction="maximize", mode="accuracy_cost"):
    """Build frontier.json mirroring Meta-Harness frontier_val.json structure.

    Tracks per-task best candidate, overall best candidate, and the Pareto
    frontier sorted by descending quality then ascending cost.
    """
    frontier = {}
    for entry in entries:
        per_task = entry.get("per_task") or {}
        for task_id, task_score in per_task.items():
            current = frontier.get(task_id)
            if current is None or is_better_score(float(task_score), float(current["score"]), direction):
                frontier[task_id] = dict(
                    best_candidate=entry["name"],
                    snapshot_id=entry["snapshot_id"],
                    score=round(float(task_score), 6),
                )

    pareto = compute_pareto_frontier(entries, direction=direction, mode=mode)
    frontier["_pareto"] = [
        dict(
            candidate=item["name"],
            snapshot_id=item["snapshot_id"],
            score=round(float(item["score"]), 6),
            avg_cost=round(float(item.get("avg_cost", 0.0)), 4),
        )
        for item in pareto
    ]
    if pareto:
        top = pareto[0]
        frontier["_best"] = dict(
            candidate=top["name"],
            snapshot_id=top["snapshot_id"],
            score=round(float(top["score"]), 6),
            avg_cost=round(float(top.get("avg_cost", 0.0)), 4),
        )
    return frontier
