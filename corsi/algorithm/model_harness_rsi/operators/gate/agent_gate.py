# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Scene-specific Gate preserving the standalone Agent acceptance policy."""

from collections.abc import Mapping

from corsi.contracts.interfaces import GateOperator
from corsi.contracts.models import Decision
from corsi.substrate.configuration import fields, number


class AgentGate(GateOperator):
    retry_safe = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(
            config,
            dict(
                require_strict_improvement=True,
                minimum_retention=1.0,
                maximum_token_ratio=2.0,
                gain_token_ratio_cap=None,
                gain_token_ratio_min_delta=0.05,
                leap_retention_min_gain=None,
                pareto_tie_token_ratio=None,
                pareto_tie_minimum_retention=1.0,
                pareto_tie_only_after_model_promotion=True,
                allow_recovered_incomplete_usage=False,
            ),
        )
        if not isinstance(result["require_strict_improvement"], bool):
            raise ValueError("require_strict_improvement must be boolean")
        number(result["minimum_retention"], "minimum_retention", inclusive=True)
        if result["minimum_retention"] > 1:
            raise ValueError("minimum_retention must be at most one")
        number(result["maximum_token_ratio"], "maximum_token_ratio")
        if result["gain_token_ratio_cap"] is not None:
            number(result["gain_token_ratio_cap"], "gain_token_ratio_cap")
            if result["gain_token_ratio_cap"] < result["maximum_token_ratio"]:
                raise ValueError("gain_token_ratio_cap must be at least maximum_token_ratio")
        number(result["gain_token_ratio_min_delta"], "gain_token_ratio_min_delta", inclusive=True)
        if result["leap_retention_min_gain"] is not None:
            number(result["leap_retention_min_gain"], "leap_retention_min_gain")
        if result["pareto_tie_token_ratio"] is not None:
            number(result["pareto_tie_token_ratio"], "pareto_tie_token_ratio")
            if result["pareto_tie_token_ratio"] > 1:
                raise ValueError("pareto_tie_token_ratio must be at most one")
        number(
            result["pareto_tie_minimum_retention"],
            "pareto_tie_minimum_retention",
            inclusive=True,
        )
        if result["pareto_tie_minimum_retention"] > 1:
            raise ValueError("pareto_tie_minimum_retention must be at most one")
        if not isinstance(result["pareto_tie_only_after_model_promotion"], bool):
            raise ValueError("pareto_tie_only_after_model_promotion must be boolean")
        if not isinstance(result["allow_recovered_incomplete_usage"], bool):
            raise ValueError("allow_recovered_incomplete_usage must be boolean")
        return result

    def __init__(self, **config):
        self.config = self.normalize_config(config, base_dir=None)

    def run(self, request, ctx):
        handoff = getattr(request, "coevolution_handoff", None)
        return self.decide(
            request.candidate_val,
            request.parent_val,
            ctx,
            coevolution_handoff=handoff,
        )

    def decide(self, candidate_val, parent_val, ctx, *, coevolution_handoff=None):
        if any(report["split"] != "val" or not report["complete"] for report in (candidate_val, parent_val)):
            raise ValueError("Agent Gate requires complete formal Validation evaluations")
        enforce_usage = not self.config["allow_recovered_incomplete_usage"]
        if any(
            (enforce_usage and report.get("usage_complete") is False)
            or any(item.get("status", "graded") != "graded" for item in report["items"])
            for report in (candidate_val, parent_val)
        ):
            return Decision(False, "Validation contains failed tasks or incomplete usage; promotion refused")
        parent = {(item["task_id"], item["repetition"]): item["scores"]["correct"] for item in parent_val["items"]}
        child = {(item["task_id"], item["repetition"]): item["scores"]["correct"] for item in candidate_val["items"]}
        if parent.keys() != child.keys() or not parent:
            raise ValueError("Agent Gate requires matching per-task coverage")
        solved = {key for key, score in parent.items() if score == 1}
        retained = sum(child.get(key) == 1 for key in solved) if solved else 0
        retention = retained / len(solved) if solved else 1
        missed = len(solved) - retained
        before, after = parent_val["metrics"], candidate_val["metrics"]
        quality = (
            after["correct"] > before["correct"]
            if self.config["require_strict_improvement"]
            else after["correct"] >= before["correct"]
        )
        effective_max_ratio = self.config["maximum_token_ratio"]
        gain_cap = self.config["gain_token_ratio_cap"]
        gain = after["correct"] - before["correct"]
        min_delta = self.config["gain_token_ratio_min_delta"]
        leap_gain = self.config["leap_retention_min_gain"]
        retention_ok = retention >= self.config["minimum_retention"] or (
            leap_gain is not None and gain >= leap_gain and missed <= 1
        )
        if gain_cap is not None and retention_ok and gain >= min_delta:
            alpha = min(1.0, max(0.0, (gain - min_delta) / 0.15))
            effective_max_ratio = effective_max_ratio + alpha * (gain_cap - effective_max_ratio)
        cost_ok = after["tokens"] <= before["tokens"] * effective_max_ratio
        accepted = quality and retention_ok and cost_ok
        if accepted:
            return Decision(True, f"quality_ok={quality}; retention={retention}; token_ratio_ok={cost_ok}")

        pareto_ratio = self.config["pareto_tie_token_ratio"]
        if pareto_ratio is not None:
            handoff = coevolution_handoff if isinstance(coevolution_handoff, Mapping) else None
            m_to_h_active = isinstance(handoff, Mapping) and bool(handoff.get("m_to_h_pruning_active"))
            gate_enabled = m_to_h_active if self.config["pareto_tie_only_after_model_promotion"] else True
            pareto_cost_ok = (
                after["tokens"] <= before["tokens"] * pareto_ratio if before["tokens"] > 0 else after["tokens"] <= 0
            )
            pareto_accepted = (
                gate_enabled
                and after["correct"] >= before["correct"]
                and retention >= self.config["pareto_tie_minimum_retention"]
                and pareto_cost_ok
            )
            if pareto_accepted:
                return Decision(
                    True,
                    f"quality_ok=True; retention={retention}; token_ratio_ok=True; mode=m_to_h_pareto_tie",
                )

        return Decision(False, f"quality_ok={quality}; retention={retention}; token_ratio_ok={cost_ok}")
