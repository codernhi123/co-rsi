# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Compare original formal values; ties are accepted without a tolerance band."""

import json
import math

from corsi.contracts.interfaces import GateOperator
from corsi.contracts.models import Decision
from corsi.contracts.validation import OperatorConfigurationError


class SimpleHillclimbGate(GateOperator):
    retry_safe = True

    def __init__(self, strict=False):
        if not isinstance(strict, bool):
            raise OperatorConfigurationError("strict must be a boolean")
        self.strict = strict

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        from corsi.substrate.configuration import fields

        result = fields(config, dict(strict=False))
        cls(**result)
        return result if result["strict"] else {}

    def decide(self, candidate_val, parent_val, ctx):
        metric, direction = ctx.config["primary_metric"], ctx.config["direction"]
        if direction not in ("maximize", "minimize"):
            raise OperatorConfigurationError("Unknown optimization direction")
        if not all(r["split"] == "val" and r["complete"] for r in (candidate_val, parent_val)):
            raise OperatorConfigurationError("Gate requires complete formal summaries")
        child, parent = candidate_val["metrics"][metric], parent_val["metrics"][metric]
        if any(type(v) not in (int, float) or not math.isfinite(v) for v in (child, parent)):
            raise OperatorConfigurationError("Gate values must be finite")
        accepted = child >= parent if direction == "maximize" else child <= parent
        if self.strict:
            accepted = child > parent if direction == "maximize" else child < parent
        return Decision(
            accepted,
            json.dumps(
                dict(
                    metric=metric,
                    direction=direction,
                    parent=parent,
                    candidate=child,
                    accepted=accepted,
                ),
                sort_keys=True,
            ),
        )
