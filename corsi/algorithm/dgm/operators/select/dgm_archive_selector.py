# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DGM archive parent selector."""

import math
import random

from corsi.algorithm.dgm.config import CHOOSE_METHODS
from corsi.contracts.interfaces import SelectOperator
from corsi.contracts.models import Selection
from corsi.substrate.configuration import fields, integer


def score_weight(score):
    """Sigmoid parent score weighting from DGM: 1 / (1 + exp(-10 * (score - 0.5)))."""
    clamped = max(-50.0, min(50.0, -10.0 * (score - 0.5)))
    return 1.0 / (1.0 + math.exp(clamped))


def parent_weights(archive_entries, method):
    """Compute unnormalized selection weights matching DGM's choose_selfimproves."""
    if not archive_entries:
        raise ValueError("DGM selection requires a nonempty archive")
    if method == "score_prop":
        return [score_weight(entry["score"]) for entry in archive_entries]
    if method == "score_child_prop":
        return [score_weight(entry["score"]) / (1.0 + entry["children_count"]) for entry in archive_entries]
    if method == "random":
        return [1.0 for _ in archive_entries]
    raise ValueError(f"Weights are not defined for selection method: {method}")


def choose_parents(archive_entries, count, *, method, rng):
    """Select parent snapshot IDs from the DGM archive."""
    if not archive_entries:
        raise ValueError("DGM selection requires a nonempty archive")
    eligible = [entry for entry in archive_entries if entry.get("valid_parent", True)]
    if not eligible:
        eligible = list(archive_entries)
    if method == "no_darwin":
        return [eligible[-1]["snapshot_id"]]
    if method == "best":
        ranked = sorted(eligible, key=lambda item: item["score"], reverse=True)
        picked = [item["snapshot_id"] for item in ranked[: min(count, len(ranked))]]
        if len(picked) < count:
            picked.extend(rng.choices(picked, k=count - len(picked)))
        return picked
    weights = parent_weights(eligible, method)
    ids = [entry["snapshot_id"] for entry in eligible]
    return rng.choices(ids, weights=weights, k=count)


def choose_entry(entry_info, *, enable_meta_entries, meta_entry_prob, rng):
    """Choose either a meta-improvement target or a failed/sample Train task ID."""
    empty_ids = list(entry_info.get("empty_ids", ()))
    unresolved_ids = list(entry_info.get("unresolved_ids", ()))
    resolved_ids = list(entry_info.get("resolved_ids", ()))
    total = len(empty_ids) + len(unresolved_ids) + len(resolved_ids)
    if enable_meta_entries and total > 0:
        if len(empty_ids) >= 0.1 * total and rng.random() < meta_entry_prob:
            return "solve_empty_patches"
        if rng.random() < meta_entry_prob:
            return "solve_stochasticity"
        if entry_info.get("has_context_length_error") and rng.random() < meta_entry_prob:
            return "solve_contextlength"
    pool = unresolved_ids or empty_ids or resolved_ids
    if not pool:
        return "solve_stochasticity"
    return rng.choice(pool)


class DGMArchiveSelector(SelectOperator):
    """Select one parent from the DGM archive using score and child-count weighting."""

    retry_safe = True
    execution_mode = "in_process"

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(config, dict(method="score_child_prop", seed=42))
        if result["method"] not in CHOOSE_METHODS:
            raise ValueError(f"Unsupported DGM selection method: {result['method']}")
        integer(result["seed"], "seed")
        return result

    def __init__(self, method="score_child_prop", seed=42):
        self.method = method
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
            raise ValueError("DGMArchiveSelector requires at least one retained record")
        tree = lineage_tree(all_retained)
        primary_metric = ctx.config.get("primary_metric")
        direction = str(ctx.config.get("direction", "maximize"))
        sign = -1.0 if direction == "minimize" else 1.0
        entries = []
        for rec in retained:
            val = ctx.state.val_score(rec.snapshot_id)
            score = None
            if val is not None and val.metrics:
                score = (
                    val.metrics.get(primary_metric)
                    if isinstance(primary_metric, str) and primary_metric in val.metrics
                    else next(iter(val.metrics.values()))
                )
            if score is None and rec.train_task_scores:
                score = sum(rec.train_task_scores.values()) / len(rec.train_task_scores)
            entries.append(
                dict(
                    snapshot_id=rec.snapshot_id,
                    score=sign * float(score or 0.0),
                    children_count=len(tree.get(rec.snapshot_id, ()))
                    + int(getattr(rec, "child_scratch_count", 0) or 0),
                )
            )
        step = int(getattr(request, "step", 0) or 0)
        rng = random.Random(self.seed + len(all_records) + step)
        parent_id = choose_parents(entries, 1, method=self.method, rng=rng)[0]
        return Selection(parent_id=parent_id)

    def select(
        self,
        versions,
        history,
        ctx,
        *,
        archive=None,
        choose_method=None,
        selection_seed=None,
    ):
        if archive:
            entries = list(archive)
        else:
            if not versions:
                raise ValueError("DGMArchiveSelector requires at least one version")
            children = {}
            for item in history:
                if item.parent_id is not None:
                    children[item.parent_id] = children.get(item.parent_id, 0) + 1
            entries = [
                dict(
                    snapshot_id=version.snapshot_id,
                    score=float(version.val_score or 0.0),
                    children_count=children.get(version.snapshot_id, 0),
                )
                for version in versions
            ]
        method = self.method if choose_method is None else choose_method
        seed = self.seed + len(history) if selection_seed is None else selection_seed
        rng = random.Random(seed)
        parent_id = choose_parents(entries, 1, method=method, rng=rng)[0]
        return Selection(parent_id=parent_id)
