# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Single formal metric, most recent acceptance, then stable snapshot identity."""

import math

from corsi.contracts.interfaces import SelectOperator
from corsi.contracts.models import Selection
from corsi.contracts.validation import OperatorConfigurationError


def best_version(versions, direction):
    if direction not in ("maximize", "minimize"):
        raise OperatorConfigurationError("Unknown optimization direction")
    if not versions:
        raise OperatorConfigurationError("No eligible parent")
    if any(type(v.val_score) not in (int, float) or not math.isfinite(v.val_score) for v in versions):
        raise OperatorConfigurationError("Eligible parents require finite formal Validation scores")
    sign = -1 if direction == "maximize" else 1
    return min(versions, key=lambda v: (sign * v.val_score, -v.accepted_order, v.snapshot_id))


class GreedyBest(SelectOperator):
    retry_safe = True
    execution_mode = "in_process"

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        from corsi.substrate.configuration import fields

        return fields(config, {})

    @staticmethod
    def select(versions, history, ctx):
        return Selection(best_version(versions, ctx.config["direction"]).snapshot_id)

    def run(self, request, ctx):
        """Select best retained candidate from ctx.state with saturation tie-breaking."""
        if type(self).select is not GreedyBest.select:
            return super().run(request, ctx)
        from corsi.orchestration.search.queries import exploration_saturation

        req_versions = getattr(request, "versions", None)
        eligible_ids = {v.snapshot_id for v in req_versions} if req_versions else None
        direction = ctx.config.get("direction", "maximize")
        if direction not in ("maximize", "minimize"):
            raise OperatorConfigurationError("Unknown optimization direction")
        retained = ctx.state.records(tiers=("retained",))
        if eligible_ids is not None:
            retained = [r for r in retained if r.snapshot_id in eligible_ids]
            if not retained:
                return Selection(best_version(req_versions, direction).snapshot_id)
        if not retained:
            raise OperatorConfigurationError("No eligible parent")
        sign = -1.0 if direction == "maximize" else 1.0
        primary_metric = (ctx.config or {}).get("primary_metric")
        scored: list[tuple[float, float, int, str]] = []
        for idx, rec in enumerate(retained):
            val = ctx.state.val_score(rec.snapshot_id)
            if val is None or not val.metrics:
                continue
            if primary_metric is not None:
                primary = val.metrics.get(primary_metric)
            else:
                primary = next(iter(val.metrics.values()), None)
            if primary is None:
                continue
            primary_f = float(primary)
            if not math.isfinite(primary_f):
                raise OperatorConfigurationError(f"Non-finite validation score for {rec.snapshot_id}")
            scored.append((sign * primary_f, exploration_saturation(rec), -idx, rec.snapshot_id))
        if not scored:
            return Selection(retained[-1].snapshot_id)
        return Selection(min(scored)[3])
