# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""HyperAgents (DGM-H) dynamic-midpoint parent selector."""

import math
import random

from corsi.algorithm.hyperagents.config import CHILD_PENALTY_MODES, PARENT_SELECTION_METHODS
from corsi.contracts.interfaces import SelectOperator
from corsi.contracts.models import Selection
from corsi.substrate.configuration import fields, integer, number


def adjusted_score(entry, *, score_split="train"):
    """Return node score for parent selection, matching official get_saved_score semantics.

    When score_split == 'val' and a Validation summary scalar score is available,
    use val_score (adjusted by staged_eval_frac only if Val itself was staged);
    otherwise fall back to Train score adjusted by staged_eval_frac when full eval did not run.
    """
    if score_split == "val" and entry.get("val_score") is not None:
        val_score = float(entry["val_score"])
        if not entry.get("val_full_eval", True):
            return val_score * float(entry.get("staged_eval_frac", 1.0))
        return val_score
    score = entry.get("score")
    if score is None:
        return None
    score = float(score)
    if not entry.get("run_full_eval", True):
        frac = float(entry.get("staged_eval_frac", 1.0))
        return score * frac
    return score


def score_weight(score, mid_point, *, sigmoid_scale=10.0):
    """Dynamic-midpoint sigmoid weighting: 1 / (1 + exp(-lambda * (score - mid_point)))."""
    clamped = max(-50.0, min(50.0, -float(sigmoid_scale) * (float(score) - float(mid_point))))
    return 1.0 / (1.0 + math.exp(clamped))


def child_penalty(children_count, *, mode="exp_cubic"):
    """Down-weight heavily branched parents (official exp(-(n/8)^3) or paper Appendix A.2 1/(1+n))."""
    count = max(0, int(children_count))
    if mode == "exp_cubic":
        return math.exp(-((count / 8.0) ** 3))
    if mode == "inverse":
        return 1.0 / (1.0 + count)
    raise ValueError(f"Unsupported child penalty mode: {mode}")


def _eligible_candidates(archive_entries, *, score_split="train"):
    eligible = []
    for entry in archive_entries:
        if not entry.get("valid_parent", True):
            continue
        score = adjusted_score(entry, score_split=score_split)
        if score is not None:
            eligible.append((entry, score))
    if not eligible and archive_entries:
        fallback = archive_entries[0]
        fallback_score = fallback.get("val_score") if score_split == "val" else fallback.get("score")
        eligible.append((fallback, float(fallback_score or 0.0)))
    return eligible


def parent_weights(
    archive_entries,
    method,
    *,
    top_k_midpoint=3,
    sigmoid_scale=10.0,
    child_penalty_mode="exp_cubic",
    score_split="train",
):
    """Compute unnormalized selection weights matching HyperAgents select_parent."""
    eligible = _eligible_candidates(archive_entries, score_split=score_split)
    if not eligible:
        raise ValueError("HyperAgents selection requires a nonempty archive")
    if method == "random":
        return [1.0 for _ in eligible]
    scores = [score for _, score in eligible]
    top_k = sorted(scores, reverse=True)[: max(1, int(top_k_midpoint))]
    mid_point = sum(top_k) / len(top_k)
    s_weights = [score_weight(score, mid_point, sigmoid_scale=sigmoid_scale) for score in scores]
    if method == "score_prop":
        return s_weights
    if method == "score_child_prop":
        return [
            s * child_penalty(entry.get("children_count", 0), mode=child_penalty_mode)
            for (entry, _), s in zip(eligible, s_weights, strict=True)
        ]
    raise ValueError(f"Weights are not defined for selection method: {method}")


def choose_parent(
    archive_entries,
    *,
    method="score_child_prop",
    rng=None,
    top_k_midpoint=3,
    sigmoid_scale=10.0,
    child_penalty_mode="exp_cubic",
    score_split="train",
):
    """Select one parent snapshot ID from the HyperAgents archive."""
    if not archive_entries:
        raise ValueError("HyperAgents selection requires a nonempty archive")
    rng = rng or random.Random(42)
    eligible = _eligible_candidates(archive_entries, score_split=score_split)
    if method == "latest":
        return eligible[-1][0]["snapshot_id"]
    if method == "best":
        best_entry, _ = max(eligible, key=lambda pair: pair[1])
        return best_entry["snapshot_id"]
    if method == "random":
        return rng.choice(eligible)[0]["snapshot_id"]
    weights = parent_weights(
        archive_entries,
        method,
        top_k_midpoint=top_k_midpoint,
        sigmoid_scale=sigmoid_scale,
        child_penalty_mode=child_penalty_mode,
        score_split=score_split,
    )
    total = sum(weights)
    ids = [entry["snapshot_id"] for entry, _ in eligible]
    if total <= 0.0:
        return rng.choice(ids)
    return rng.choices(ids, weights=weights, k=1)[0]


class HyperAgentsParentSelector(SelectOperator):
    """Select one parent from the HyperAgents archive using dynamic top-k midpoint weighting."""

    retry_safe = True
    execution_mode = "in_process"

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(
            config,
            dict(
                method="score_child_prop",
                child_penalty_mode="exp_cubic",
                top_k_midpoint=3,
                sigmoid_scale=10.0,
                seed=42,
            ),
        )
        if result["method"] not in PARENT_SELECTION_METHODS:
            raise ValueError(f"Unsupported HyperAgents selection method: {result['method']}")
        if result["child_penalty_mode"] not in CHILD_PENALTY_MODES:
            raise ValueError(f"Unsupported child penalty mode: {result['child_penalty_mode']}")
        integer(result["top_k_midpoint"], "top_k_midpoint", 1)
        number(result["sigmoid_scale"], "sigmoid_scale", 0.0, inclusive=False)
        integer(result["seed"], "seed")
        return result

    def __init__(
        self,
        method="score_child_prop",
        child_penalty_mode="exp_cubic",
        top_k_midpoint=3,
        sigmoid_scale=10.0,
        seed=42,
    ):
        self.method = method
        self.child_penalty_mode = child_penalty_mode
        self.top_k_midpoint = top_k_midpoint
        self.sigmoid_scale = sigmoid_scale
        self.seed = seed

    def run(self, request, ctx):
        """Orthogonal parent selection backed by RunState."""
        if ctx.state is None:
            return super().run(request, ctx)
        from corsi.orchestration.search.queries import lineage_tree

        all_records = ctx.state.records()
        all_retained = [rec for rec in all_records if rec.tier == "retained"]
        explicit_versions = getattr(request, "versions", None)
        if explicit_versions is not None:
            allowed_ids = {
                v.snapshot_id if hasattr(v, "snapshot_id") else str(v)
                for v in explicit_versions
            }
            retained = [rec for rec in all_retained if rec.snapshot_id in allowed_ids]
        else:
            retained = all_retained
        if not retained:
            raise ValueError("HyperAgentsParentSelector requires at least one retained record")
        tree = lineage_tree(all_retained)
        primary_metric = ctx.config.get("primary_metric")
        direction = str(ctx.config.get("direction", "maximize"))
        sign = -1.0 if direction == "minimize" else 1.0
        entries = []
        for rec in retained:
            val = ctx.state.val_score(rec.snapshot_id)
            val_num = None
            if val is not None and val.metrics:
                val_num = (
                    val.metrics.get(primary_metric)
                    if isinstance(primary_metric, str) and primary_metric in val.metrics
                    else next(iter(val.metrics.values()))
                )
            train_num = None
            if rec.train_task_scores:
                train_num = sum(rec.train_task_scores.values()) / len(rec.train_task_scores)
            elif rec.train_metrics:
                train_num = (
                    rec.train_metrics.get(primary_metric)
                    if isinstance(primary_metric, str) and primary_metric in rec.train_metrics
                    else next(iter(rec.train_metrics.values()))
                )
            score = sign * float(val_num if val_num is not None else (train_num or 0.0))
            entries.append(
                dict(
                    snapshot_id=rec.snapshot_id,
                    score=score,
                    val_score=sign * float(val_num) if val_num is not None else None,
                    children_count=len(tree.get(rec.snapshot_id, ()))
                    + int(getattr(rec, "child_scratch_count", 0) or 0),
                    valid_parent=True,
                    run_full_eval=True,
                    val_full_eval=True,
                )
            )
        step = int(getattr(request, "step", 0) or 0)
        parent_id = choose_parent(
            entries,
            method=self.method,
            rng=random.Random(self.seed + len(all_records) + step),
            top_k_midpoint=self.top_k_midpoint,
            sigmoid_scale=self.sigmoid_scale,
            child_penalty_mode=self.child_penalty_mode,
            score_split="val" if any(item["val_score"] is not None for item in entries) else "train",
        )
        return Selection(parent_id=parent_id)

    def select(
        self,
        versions,
        history,
        ctx,
        *,
        archive=(),
        parent_selection=None,
        selection_seed=None,
        top_k_midpoint=None,
        sigmoid_scale=None,
        child_penalty_mode=None,
    ):
        if archive:
            entries = list(archive)
        else:
            if not versions:
                raise ValueError("HyperAgentsParentSelector requires at least one version")
            children = {}
            for item in history:
                if item.parent_id is not None:
                    children[item.parent_id] = children.get(item.parent_id, 0) + 1
            entries = [
                dict(
                    snapshot_id=version.snapshot_id,
                    score=float(version.val_score or 0.0),
                    children_count=children.get(version.snapshot_id, 0),
                    valid_parent=True,
                    run_full_eval=True,
                )
                for version in versions
            ]
        method = parent_selection if parent_selection is not None else self.method
        seed = selection_seed if selection_seed is not None else self.seed + len(history)
        top_k = top_k_midpoint if top_k_midpoint is not None else self.top_k_midpoint
        sigmoid = sigmoid_scale if sigmoid_scale is not None else self.sigmoid_scale
        penalty = child_penalty_mode if child_penalty_mode is not None else self.child_penalty_mode
        parent_id = choose_parent(
            entries,
            method=method,
            rng=random.Random(seed),
            top_k_midpoint=top_k,
            sigmoid_scale=sigmoid,
            child_penalty_mode=penalty,
        )
        return Selection(parent_id=parent_id)
