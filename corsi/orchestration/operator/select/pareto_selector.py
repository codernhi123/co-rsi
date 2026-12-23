# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Seeded sampling of the formal effect/target-cost nondominated frontier."""

import random

from corsi.contracts.interfaces import SelectOperator
from corsi.contracts.models import Selection
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.shared.score_interpretation import cost, direction, finite
from corsi.substrate.configuration import fields, text


class ParetoSelector(SelectOperator):
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(config, {}, ("cost_metric",))
        cls(**result)
        return result

    def __init__(self, cost_metric):
        self.cost_metric = text(cost_metric, "cost_metric")

    def select(self, versions, history, ctx):
        if not versions or len({v.conditions_id for v in versions}) != 1 or not versions[0].conditions_id:
            raise InvalidOperatorOutput("Pareto selection requires comparable formal versions")
        points = []
        units = set()
        for version in sorted(versions, key=lambda v: v.snapshot_id):
            value, unit = cost(version.metrics, version.metric_definitions, self.cost_metric)
            units.add(unit)
            points.append((version.snapshot_id, direction(ctx) * finite(version.val_score, "score"), value))
        if len(units) != 1:
            raise InvalidOperatorOutput("Incomparable cost units")

        def dominates(other, point):
            return other[1] >= point[1] and other[2] <= point[2] and (other[1] > point[1] or other[2] < point[2])

        frontier = [point for point in points if not any(dominates(other, point) for other in points)]
        return Selection(random.Random(ctx.config.get("seed", 0)).choice(frontier)[0])
