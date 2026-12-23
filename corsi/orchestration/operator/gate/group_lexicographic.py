# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Task-configured per-role comparison of formal, comparable evaluation reports."""

import math

from corsi.contracts.interfaces import GateOperator
from corsi.contracts.models import Decision
from corsi.substrate.configuration import fields


class GroupLexicographic(GateOperator):
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        value = fields(config, {}, ("criteria",))
        if not isinstance(value["criteria"], list) or not value["criteria"]:
            raise ValueError("Task comparison criteria are required")
        for criterion in value["criteria"]:
            error = "Each criterion requires a metric and direction"
            if not isinstance(criterion, dict) or set(criterion) != {"metric", "direction"}:
                raise ValueError(error)
            metric = criterion["metric"]
            if not isinstance(metric, str) or not metric or criterion["direction"] not in ("minimize", "maximize"):
                raise ValueError(error)
            remainder = metric.replace("{agent}", "")
            if "{" in remainder or "}" in remainder:
                raise ValueError(error)
        return value

    def __init__(self, criteria):
        self.criteria = criteria

    def decide(self, candidate_val, parent_val, ctx):
        if any(not r["complete"] or r["split"] != "val" for r in (candidate_val, parent_val)):
            return Decision(False, "Incomplete formal group evaluation")
        if candidate_val["conditions"] != parent_val["conditions"]:
            raise ValueError("Group evaluations use different conditions")
        pairs = []
        for criterion in self.criteria:
            key = criterion["metric"].replace("{agent}", ctx.config["agent_id"])
            if candidate_val["conditions"]["metrics"].get(key, {}).get("direction") != criterion["direction"]:
                raise ValueError("Task metric direction differs from the Gate configuration")
            values = [r["metrics"].get(key) for r in (candidate_val, parent_val)]
            if any(type(v) not in (int, float) or not math.isfinite(v) for v in values):
                raise ValueError("Task group metric is missing or non-finite")
            sign = 1 if criterion["direction"] == "minimize" else -1
            pairs.append(tuple(sign * v for v in values))
        accepted = tuple(v[0] for v in pairs) < tuple(v[1] for v in pairs)
        return Decision(
            accepted,
            "Task-defined role metrics improved" if accepted else "Retain this role's parent",
        )
