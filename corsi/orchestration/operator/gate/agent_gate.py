# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Scene-specific Gate preserving the standalone Agent acceptance policy."""

from corsi.contracts.interfaces import GateOperator
from corsi.contracts.models import Decision
from corsi.contracts.validation import InvalidEvaluationResult
from corsi.substrate.configuration import fields, number, text


class AgentGate(GateOperator):
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        config = dict(config)
        quality_metric = config.pop("quality_metric", "correct")
        text(quality_metric, "quality_metric")
        result = fields(
            config,
            dict(require_strict_improvement=True, minimum_retention=1.0, maximum_token_ratio=2.0),
        )
        if not isinstance(result["require_strict_improvement"], bool):
            raise ValueError("require_strict_improvement must be boolean")
        number(result["minimum_retention"], "minimum_retention", inclusive=True)
        if result["minimum_retention"] > 1:
            raise ValueError("minimum_retention must be at most one")
        number(result["maximum_token_ratio"], "maximum_token_ratio")
        if quality_metric != "correct":
            result["quality_metric"] = quality_metric
        return result

    def __init__(self, **config):
        self.config = self.normalize_config(config, base_dir=None)

    def decide(self, candidate_val, parent_val, ctx):
        if any(report["split"] != "val" or not report["complete"] for report in (candidate_val, parent_val)):
            raise ValueError("Agent Gate requires complete formal Validation evaluations")
        c_cond = (candidate_val.get("conditions") or {}).get("conditions_id") or candidate_val.get("conditions_id", "")
        p_cond = (parent_val.get("conditions") or {}).get("conditions_id") or parent_val.get("conditions_id", "")
        if (c_cond or p_cond) and c_cond != p_cond:
            raise InvalidEvaluationResult("Candidate and parent validation conditions_id mismatch")
        if any(
            report.get("usage_complete") is False
            or any(item.get("status", "graded") != "graded" for item in report["items"])
            for report in (candidate_val, parent_val)
        ):
            return Decision(False, "Validation contains failed tasks or incomplete usage; promotion refused")
        metric = self.config.get("quality_metric", "correct")
        parent = {(item["task_id"], item["repetition"]): item["scores"][metric] for item in parent_val["items"]}
        child = {(item["task_id"], item["repetition"]): item["scores"][metric] for item in candidate_val["items"]}
        if parent.keys() != child.keys() or not parent:
            raise ValueError("Agent Gate requires matching per-task coverage")
        solved = {key for key, score in parent.items() if score == 1}
        retention = sum(child.get(key) == 1 for key in solved) / len(solved) if solved else 1
        before, after = parent_val["metrics"], candidate_val["metrics"]
        quality = (
            after[metric] > before[metric]
            if self.config["require_strict_improvement"]
            else after[metric] >= before[metric]
        )
        cost_ok = after["tokens"] <= before["tokens"] * self.config["maximum_token_ratio"]
        accepted = quality and retention >= self.config["minimum_retention"] and cost_ok
        return Decision(accepted, f"quality_ok={quality}; retention={retention}; token_ratio_ok={cost_ok}")
