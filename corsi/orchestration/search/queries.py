# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pure-function search query helpers operating over RunState records."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from corsi.contracts.models import CandidateRecord, ValScore
from corsi.contracts.storage import StateView

_FAILED_SCRATCH_OUTCOMES = ("rejected_by_filter", "failed_rollout", "rejected_by_gate")


def lineage_tree(records: Sequence[CandidateRecord]) -> dict[str, tuple[str, ...]]:
    """Build a parent_id -> retained children map over retained records."""
    children: dict[str, list[str]] = {}
    for rec in records:
        if rec.tier != "retained":
            continue
        for parent_id in rec.parents:
            children.setdefault(parent_id, []).append(rec.snapshot_id)
    return {parent_id: tuple(ids) for parent_id, ids in children.items()}


def exploration_saturation(record: CandidateRecord) -> float:
    """Return dead-end exploration saturation ratio for one candidate record."""
    return record.child_scratch_count / (1.0 + record.child_retained_count)


def _signed_metric_vector(
    val_score: ValScore | None,
    metrics: Sequence[str],
    directions: Mapping[str, str],
) -> tuple[float, ...] | None:
    if val_score is None:
        return None
    vector: list[float] = []
    for name in metrics:
        value = val_score.metrics.get(name)
        if value is None:
            return None
        direction = directions.get(name, "maximize")
        sign = -1.0 if direction == "minimize" else 1.0
        vector.append(sign * float(value))
    return tuple(vector)


def _dominates(left: tuple[float, ...], right: tuple[float, ...]) -> bool:
    at_least = all(a >= b for a, b in zip(left, right, strict=True))
    strictly = any(a > b for a, b in zip(left, right, strict=True))
    return at_least and strictly


def pareto_frontier(
    records: Sequence[CandidateRecord],
    val_scores: Mapping[str, ValScore],
    *,
    metrics: Sequence[str],
    directions: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Return non-dominated retained snapshot IDs across the requested metrics."""
    if not metrics:
        return ()
    eff_directions = dict(directions or {})
    candidates: list[tuple[str, tuple[float, ...]]] = []
    for rec in records:
        if rec.tier != "retained":
            continue
        vec = _signed_metric_vector(val_scores.get(rec.snapshot_id), metrics, eff_directions)
        if vec is not None:
            candidates.append((rec.snapshot_id, vec))
    frontier: list[str] = []
    for snap_id, vec in candidates:
        dominated = any(
            other_id != snap_id and _dominates(other_vec, vec)
            for other_id, other_vec in candidates
        )
        if not dominated:
            frontier.append(snap_id)
    return tuple(frontier)


def complementary_parent_pairs(
    records: Sequence[CandidateRecord],
    *,
    top_k: int = 1,
    direction: str = "maximize",
) -> tuple[tuple[str, str], ...]:
    """Rank retained parent pairs by union best-score gain over train_task_scores."""
    if top_k <= 0:
        return ()
    sign = -1.0 if direction == "minimize" else 1.0
    retained = [rec for rec in records if rec.tier == "retained" and rec.train_task_scores]
    scored_pairs: list[tuple[float, str, str]] = []
    for idx, left in enumerate(retained):
        left_sum = sum(sign * v for v in left.train_task_scores.values())
        for right in retained[idx + 1:]:
            tasks = set(left.train_task_scores) | set(right.train_task_scores)
            union_sum = 0.0
            for tid in tasks:
                l_score = sign * left.train_task_scores[tid] if tid in left.train_task_scores else float("-inf")
                r_score = sign * right.train_task_scores[tid] if tid in right.train_task_scores else float("-inf")
                best = max(l_score, r_score)
                if best != float("-inf"):
                    union_sum += best
            right_sum = sum(sign * v for v in right.train_task_scores.values())
            gain = union_sum - max(left_sum, right_sum)
            scored_pairs.append((gain, left.snapshot_id, right.snapshot_id))
    scored_pairs.sort(key=lambda item: (-item[0], item[1], item[2]))
    return tuple((left_id, right_id) for _, left_id, right_id in scored_pairs[:top_k])


def failed_scratch_for_parent(
    state: StateView,
    parent_id: str,
    *,
    limit: int = 6,
) -> tuple[CandidateRecord, ...]:
    """Return recent failed or rejected scratch attempts descending from parent_id."""
    return state.records(
        tiers=("scratch",),
        origin_parent_id=parent_id,
        outcomes=_FAILED_SCRATCH_OUTCOMES,
        limit=limit,
    )


def editable_value_comparison(
    state: StateView,
    scope_guard: object,
    candidate_id: str,
    ref_ids: Sequence[str],
    *,
    paths: Sequence[str] | None = None,
    kind: str | None = None,
) -> dict[str, object]:
    """Build candidate vs reference editable file value maps from RunState views."""
    candidate = state.view(candidate_id)
    unique_refs = tuple(dict.fromkeys(ref_ids))
    ref_views = [state.view(ref) for ref in unique_refs]
    if paths is None:
        all_paths: set[str] = set(candidate.files)
        for view in ref_views:
            all_paths.update(view.files)
        selected_paths = sorted(
            path for path in all_paths if scope_guard.resolve(path) == "editable"  # type: ignore[attr-defined]
        )
    else:
        selected_paths = sorted(
            path for path in paths if scope_guard.resolve(path) == "editable"  # type: ignore[attr-defined]
        )

    def _values(view: object) -> dict[str, object]:
        result: dict[str, object] = {}
        files = view.files  # type: ignore[attr-defined]
        for path in selected_paths:
            content = files.get(path)
            if content is not None and kind == "instruction":
                content = content.decode("utf-8").replace("\r\n", "\n").rstrip("\n")
            result[path] = content
        return result

    return {
        "candidate_values": _values(candidate),
        "reference_values": [_values(view) for view in ref_views],
    }


def compact_joint_branch_views(
    state: StateView,
    anchor_id: str,
    branch_rows: Sequence[Mapping[str, object]],
) -> tuple[list[dict[str, object]], tuple[object, ...]]:
    """Compress multi-branch parent views by deduplicating shared context/ files."""
    from corsi.contracts.models import ScopeView

    anchor_view = state.view(anchor_id)
    branches: list[dict[str, object]] = []
    views: list[ScopeView] = []
    indices: dict[str, int] = {}
    for row in branch_rows:
        source_id = str(row["parent"])
        if source_id not in indices:
            indices[source_id] = len(views)
            views.append(state.view(source_id))
        branches.append(
            {
                "branch_slot": row["branch_slot"],
                "parent": source_id,
                "view_index": indices[source_id],
                "selection_reason": row["selection_reason"],
                "feedback": row["feedback"],
            }
        )
    shared = {
        path
        for path, content in anchor_view.files.items()
        if path.startswith("context/") and all(branch_view.files.get(path) == content for branch_view in views)
    }
    compact = tuple(
        ScopeView(
            branch_view.snapshot_id,
            {path: content for path, content in branch_view.files.items() if path not in shared},
        )
        for branch_view in views
    )
    return branches, compact
