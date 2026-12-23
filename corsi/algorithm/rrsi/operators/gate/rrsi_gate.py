# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""RRSI score floor, cost growth and within-band admission."""

import json

from corsi.algorithm.rrsi.operators._rrsi import finite, judge, measurement, object_json
from corsi.contracts.interfaces import GateOperator
from corsi.contracts.models import Decision
from corsi.orchestration.operator.shared.score_interpretation import fraction, solved
from corsi.substrate.configuration import fields, number


class RRSIGate(GateOperator):
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(config, dict(max_cost=None, min_retention=None, success_threshold=None))
        if result["max_cost"] is not None:
            number(result["max_cost"], "max_cost", 0, inclusive=True)
        if result["min_retention"] is not None:
            fraction(result["min_retention"], "min_retention")
            finite(result["success_threshold"], "success_threshold")
        return result

    def __init__(self, max_cost=None, min_retention=None, success_threshold=None):
        self.config = self.normalize_config(
            dict(max_cost=max_cost, min_retention=min_retention, success_threshold=success_threshold),
            base_dir=None,
        )

    def decide(self, candidate_val, parent_val, ctx):
        state = object_json(ctx.config["rrsi_state"])
        if (
            candidate_val["conditions"] != parent_val["conditions"]
            or state["incumbent_id"] != parent_val["snapshot_id"]
        ):
            raise ValueError("RRSI requires comparable, bound parent/candidate reports")
        config = state["config"]
        parent = measurement(parent_val, config, ctx.config["primary_metric"], ctx.config["direction"])
        candidate = measurement(candidate_val, config, ctx.config["primary_metric"], ctx.config["direction"])
        screen = object_json(ctx.config["filter_metadata"])
        if (
            screen.get("schema") != "corsi.rrsi.screen.v1"
            or screen.get("parent_id") != parent_val["snapshot_id"]
            or screen.get("candidate_id") != candidate_val["snapshot_id"]
        ):
            raise ValueError("Missing bound RRSI screening evidence")
        components = set(screen["components"])
        if not components <= config["components"].keys():
            raise ValueError("Unverified RRSI component")
        novelty = len((components & set(config["structural_components"])) - set(state["winning_components"]))
        result = judge(
            candidate,
            parent,
            finite(state["best_score"], "best_score"),
            finite(state["delta"], "delta"),
            novelty,
            config,
        )
        domain_ok = self.config["max_cost"] is None or candidate["cost"] <= self.config["max_cost"]
        if self.config["min_retention"] is not None:
            sign = 1 if ctx.config["direction"] == "maximize" else -1
            previous = solved(parent_val, ctx.config["primary_metric"], self.config["success_threshold"], sign)
            current = solved(candidate_val, ctx.config["primary_metric"], self.config["success_threshold"], sign)
            retention = len(previous & current) / len(previous) if previous else 1.0
            domain_ok = domain_ok and retention >= self.config["min_retention"]
            result["retention"] = retention
        result.update(candidate=candidate, incumbent=parent, domain_ok=domain_ok)
        if not domain_ok:
            result.update(accepted=False, reason="domain_guard")
        return Decision(result["accepted"], json.dumps(result, sort_keys=True, allow_nan=False))
