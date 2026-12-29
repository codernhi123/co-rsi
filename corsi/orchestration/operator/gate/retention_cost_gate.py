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
    execution_mode = "in_process"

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

    def run(self, request, ctx):
        """Compare GateInput ValScore or EvalReport objects on gain, retention and cost."""
        if (
            type(self).decide is not RetentionCostGate.decide
            or getattr(request, "pairwise_report", None) is not None
        ):
            return super().run(request, ctx)
        from collections.abc import Mapping

        from corsi.contracts.models import ValScore
        from corsi.contracts.validation import InvalidEvaluationResult, OperatorConfigurationError

        cand, parent = request.candidate_val, request.parent_val
        if isinstance(cand, Mapping) and isinstance(parent, Mapping):
            return super().run(request, ctx)

        dir_mode = (ctx.config or {}).get("direction", "maximize")
        if dir_mode not in ("maximize", "minimize"):
            raise OperatorConfigurationError(f"Unknown optimization direction: {dir_mode!r}")

        def _extract(val):
            if isinstance(val, ValScore):
                return val.metrics, val.per_task_scores, val.conditions_id
            if isinstance(val, Mapping):
                if val.get("split") != "val" or val.get("complete") is not True:
                    raise InvalidEvaluationResult("Gate requires complete validation reports")
                cond_id = (val.get("conditions") or {}).get("conditions_id") or val.get("conditions_id", "")
                per_task = {}
                for item in val.get("items") or ():
                    tid = item.get("task_id")
                    scores = item.get("scores") or {}
                    if item.get("status") != "graded":
                        continue
                    if tid and scores:
                        m = (ctx.config or {}).get("primary_metric") or next(iter(scores))
                        if m in scores and scores[m] is not None and not isinstance(scores[m], bool):
                            per_task[str(tid)] = float(scores[m])
                return val.get("metrics", {}), per_task, str(cond_id or "")
            raise OperatorConfigurationError(f"Unsupported gate value type: {type(val).__name__}")

        c_metrics, c_tasks, c_cond = _extract(cand)
        p_metrics, p_tasks, p_cond = _extract(parent)
        if (c_cond or p_cond) and c_cond != p_cond:
            raise InvalidEvaluationResult("Candidate and parent validation conditions_id mismatch")
        if self.cost_metric not in c_metrics or self.cost_metric not in p_metrics:
            raise InvalidOperatorOutput(
                f"Missing required cost_metric {self.cost_metric!r} in validation metrics"
            )
        metric = (ctx.config or {}).get("primary_metric") or next(iter(c_metrics.keys()), "score")
        if metric not in c_metrics or metric not in p_metrics:
            raise InvalidOperatorOutput(f"Missing required gate metric {metric!r} in validation metrics")
        raw_vals = (c_metrics[metric], p_metrics[metric], c_metrics[self.cost_metric], p_metrics[self.cost_metric])
        if any(isinstance(v, bool) for v in raw_vals):
            raise InvalidOperatorOutput("Gate metric and cost values must be finite numbers, not booleans")
        sign = 1.0 if dir_mode == "maximize" else -1.0
        c_score = float(c_metrics[metric])
        p_score = float(p_metrics[metric])
        c_cost = float(c_metrics[self.cost_metric])
        p_cost = float(p_metrics[self.cost_metric])
        if not all(math.isfinite(v) for v in (c_score, p_score, c_cost, p_cost)):
            raise InvalidOperatorOutput("Gate metric and cost values must be finite")
        if c_cost < 0 or p_cost < 0:
            raise InvalidOperatorOutput(f"Target cost must be nonnegative, got cand={c_cost}, parent={p_cost}")
        improvement = sign * (c_score - p_score)
        p_solved = {k for k, v in p_tasks.items() if sign * float(v) >= sign * self.success_threshold}
        c_solved = {k for k, v in c_tasks.items() if sign * float(v) >= sign * self.success_threshold}
        retention = len(p_solved & c_solved) / len(p_solved) if p_solved else 1.0
        accepted = improvement >= self.min_gain and retention >= self.min_retention and c_cost <= self.max_cost
        return Decision(accepted, f"gain={improvement}; retention={retention}; target_cost={c_cost}")
