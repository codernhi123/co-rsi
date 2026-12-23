# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Require primary gain, solved-task retention and an explicit target cost cap."""

import math

from corsi.contracts.interfaces import GateOperator
from corsi.contracts.models import Decision
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.shared.score_interpretation import (
    cost,
    direction,
    fraction,
    gain,
    solved,
)
from corsi.substrate.configuration import fields, number, text


class RetentionCostGate(GateOperator):
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(
            config,
            {},
            ("cost_metric", "success_threshold", "min_retention", "min_gain", "max_cost"),
        )
        cls(**result)
        return result

    def __init__(self, cost_metric, success_threshold, min_retention, min_gain, max_cost):
        self.cost_metric = text(cost_metric, "cost_metric")
        self.success_threshold = number(success_threshold, "success_threshold", -math.inf)
        self.min_retention = fraction(min_retention, "min_retention")
        self.min_gain = number(min_gain, "min_gain", 0, inclusive=True)
        self.max_cost = number(max_cost, "max_cost", 0, inclusive=True)

    def decide(self, candidate_val, parent_val, ctx):
        for report in (candidate_val, parent_val):
            if report["split"] != "val" or not report["complete"] or not report.get("items"):
                raise InvalidOperatorOutput("Retention requires complete per-task Validation scores")
        if candidate_val["conditions"] != parent_val["conditions"]:
            raise InvalidOperatorOutput("Incomparable Validation conditions")
        metric = ctx.config.get("primary_metric")
        parent_solved = solved(parent_val, metric, self.success_threshold, direction(ctx))
        candidate_solved = solved(candidate_val, metric, self.success_threshold, direction(ctx))
        retention = len(parent_solved & candidate_solved) / len(parent_solved) if parent_solved else 1.0
        values = [cost(r["metrics"], r["conditions"]["metrics"], self.cost_metric) for r in (candidate_val, parent_val)]
        if values[0][1] != values[1][1]:
            raise InvalidOperatorOutput("Incomparable cost units")
        # Failure scoring is not a measurement of target cost.
        if any(item["status"] != "graded" for r in (candidate_val, parent_val) for item in r["items"]):
            raise InvalidOperatorOutput("Target cost is unavailable for failed evaluations")
        improvement = gain(candidate_val, parent_val, ctx)
        accepted = improvement >= self.min_gain and retention >= self.min_retention and values[0][0] <= self.max_cost
        return Decision(
            accepted,
            f"gain={improvement}; retention={retention}; target_cost={values[0][0]} {values[0][1]}",
        )
