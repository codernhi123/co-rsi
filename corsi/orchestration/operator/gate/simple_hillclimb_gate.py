# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Compare original formal values; ties are accepted without a tolerance band."""

import json
import math

from corsi.contracts.interfaces import GateOperator
from corsi.contracts.models import Decision
from corsi.contracts.validation import OperatorConfigurationError


class SimpleHillclimbGate(GateOperator):
    retry_safe = True
    execution_mode = "in_process"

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

    def run(self, request, ctx):
        """Compare GateInput ValScore or EvalReport values on the primary metric."""
        if (
            type(self).decide is not SimpleHillclimbGate.decide
            or getattr(request, "pairwise_report", None) is not None
        ):
            return super().run(request, ctx)
        from collections.abc import Mapping

        from corsi.contracts.evaluation import validate_comparable
        from corsi.contracts.models import ValScore
        from corsi.contracts.validation import InvalidEvaluationResult

        cand = request.candidate_val
        parent = request.parent_val
        full_feedback = bool(getattr(request, "full_feedback", False))
        metric = ctx.config.get("primary_metric")
        direction = ctx.config.get("direction", "maximize")
        if direction not in ("maximize", "minimize"):
            raise OperatorConfigurationError("Unknown optimization direction")

        cand_split = cand.get("split") if isinstance(cand, Mapping) else None
        parent_split = parent.get("split") if isinstance(parent, Mapping) else None
        is_train_gate = full_feedback and cand_split != "val" and parent_split != "val"
        expected_split = "train" if is_train_gate else "val"

        if isinstance(cand, Mapping) and isinstance(parent, Mapping):
            if is_train_gate:
                if cand.get("split") != "train" or parent.get("split") != "train":
                    raise InvalidEvaluationResult("Train Gate requires train reports")
                if cand.get("complete") is not True or parent.get("complete") is not True:
                    raise InvalidEvaluationResult("Train Gate requires complete reports")
                if "conditions" in cand or "conditions" in parent:
                    cond_p, cond_c = parent.get("conditions"), cand.get("conditions")
                    if cond_p is None or cond_c is None or cond_p != cond_c:
                        raise InvalidEvaluationResult("Train Gate requires comparable conditions")
            else:
                has_run_ids = "run_id" in cand and "run_id" in parent
                has_conditions = "conditions" in cand and "conditions" in parent
                if has_run_ids and has_conditions:
                    validate_comparable(dict(cand), dict(parent))
                else:
                    if cand.get("split") != "val" or parent.get("split") != "val":
                        raise InvalidEvaluationResult("Gate requires validation reports")
                    if cand.get("complete") is not True or parent.get("complete") is not True:
                        raise InvalidEvaluationResult("Gate requires complete validation reports")
                    if "conditions" in cand and "conditions" in parent and cand["conditions"] != parent["conditions"]:
                        raise InvalidEvaluationResult("Incomparable conditions")

        def _extract(val):
            if isinstance(val, ValScore):
                if is_train_gate:
                    raise InvalidEvaluationResult("Train Gate requires full train report mappings")
                return val.metrics, val.conditions_id
            if isinstance(val, Mapping):
                if val.get("split") != expected_split or val.get("complete") is not True:
                    raise InvalidEvaluationResult(f"Gate requires complete {expected_split} reports")
                cond_id = (val.get("conditions") or {}).get("conditions_id") or val.get("conditions_id", "")
                return val.get("metrics", {}), str(cond_id or "")
            raise OperatorConfigurationError(f"Unsupported gate value type: {type(val).__name__}")

        c_metrics, c_cond = _extract(cand)
        p_metrics, p_cond = _extract(parent)
        if (c_cond or p_cond) and c_cond != p_cond:
            raise InvalidEvaluationResult("Candidate and parent validation conditions_id mismatch")
        if metric is None:
            metric = next(iter(c_metrics.keys()), "score")
        child_val = c_metrics.get(metric)
        parent_val = p_metrics.get(metric)
        if isinstance(child_val, bool) or isinstance(parent_val, bool):
            raise OperatorConfigurationError("Gate values must be finite numbers, not booleans")
        if child_val is None or parent_val is None:
            raise OperatorConfigurationError(f"Missing gate metric: {metric!r}")
        child_f, parent_f = float(child_val), float(parent_val)
        if not math.isfinite(child_f) or not math.isfinite(parent_f):
            raise OperatorConfigurationError("Gate values must be finite")
        if self.strict:
            accepted = child_f > parent_f if direction == "maximize" else child_f < parent_f
        else:
            accepted = child_f >= parent_f if direction == "maximize" else child_f <= parent_f
        payload = dict(metric=metric, direction=direction, parent=parent_f, candidate=child_f, accepted=accepted)
        return Decision(accepted, json.dumps(payload, sort_keys=True))
