# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pure WRS parent selector implementing Co-RSI's SelectOperator contract."""

from __future__ import annotations

from collections.abc import Mapping
from random import Random

from corsi.algorithm.wallace.sampling import NodeStanding, SamplingRules, priorities
from corsi.contracts.interfaces import SelectOperator
from corsi.contracts.models import Selection
from corsi.substrate.configuration import fields


class WallaceWRSSelector(SelectOperator):
    """Select one drawable Wallace RSI parent node using Weighted Random Sampling (WRS)."""

    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        _ = base_dir
        return fields(dict(config), {})

    def run(self, request, ctx):
        versions = tuple(getattr(request, "versions", None) or ())
        history = tuple(getattr(request, "history", ()) or ())
        evo_tree = getattr(request, "evolution_tree", None)
        if isinstance(evo_tree, Mapping) and evo_tree:
            return self._select_with_inputs(versions, evo_tree, ctx)
        return self.select(versions, history, ctx)

    @staticmethod
    def select(versions, history, ctx):
        _ = history
        inputs = ctx.inputs if isinstance(getattr(ctx, "inputs", None), Mapping) else {}
        return WallaceWRSSelector._select_with_inputs(versions, inputs, ctx)

    @staticmethod
    def _select_with_inputs(versions, inputs, ctx):
        if not versions:
            raise ValueError("WallaceWRSSelector requires at least one candidate version")
        raw_standings = inputs.get("wallace_standings")
        raw_snapshot_nodes = inputs.get("wallace_snapshot_nodes")
        if not raw_standings or not isinstance(raw_snapshot_nodes, Mapping):
            rng = Random(str(getattr(ctx, "call_id", "wallace-select")))
            chosen = rng.choice(list(versions))
            return Selection(parent_id=chosen.snapshot_id)

        raw_weights = inputs.get("wallace_weights")
        if isinstance(raw_weights, Mapping):
            weights = {str(k): float(v) for k, v in raw_weights.items()}
        else:
            standings = [NodeStanding(**row) for row in raw_standings]
            seed_rate = float(inputs.get("wallace_seed_pass_rate") or 0.0)
            raw_sampling = inputs.get("wallace_sampling")
            rules = SamplingRules(**raw_sampling) if isinstance(raw_sampling, Mapping) else SamplingRules()
            weights = priorities(standings, seed_pass_rate=seed_rate, rules=rules)

        drawable = sorted(
            (v for v in versions if v.snapshot_id in raw_snapshot_nodes),
            key=lambda v: str(raw_snapshot_nodes[v.snapshot_id]),
        )
        if not drawable:
            drawable = list(versions)
            chosen = Random(str(inputs.get("wallace_draw_seed") or getattr(ctx, "call_id", "0"))).choice(drawable)
            return Selection(parent_id=chosen.snapshot_id)

        node_weights = [max(0.0, float(weights.get(str(raw_snapshot_nodes[v.snapshot_id]), 0.0))) for v in drawable]
        if sum(node_weights) <= 0.0:
            raise ValueError("WallaceWRSSelector has no positive-weight candidate version")
        draw_seed = str(inputs.get("wallace_draw_seed") or getattr(ctx, "call_id", "0"))
        chosen = Random(draw_seed).choices(drawable, weights=node_weights, k=1)[0]
        return Selection(parent_id=chosen.snapshot_id)
