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

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        from corsi.substrate.configuration import fields

        return fields(config, {})

    @staticmethod
    def select(versions, history, ctx):
        return Selection(best_version(versions, ctx.config["direction"]).snapshot_id)
