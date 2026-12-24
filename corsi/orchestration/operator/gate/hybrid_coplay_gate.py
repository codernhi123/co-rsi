# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Stateless multi-task Validation gate for official / self / hybrid RSI comparisons."""

from __future__ import annotations

from corsi.contracts.interfaces import GateOperator
from corsi.contracts.validation import OperatorConfigurationError
from corsi.kernel.evaluation.admission import admit_dataset, finite


class HybridCoPlayGate(GateOperator):
    """Compare Parent vs Candidate across multi-task Validation reports."""

    retry_safe = True

    def __init__(
        self,
        mode: str = "hybrid",
        strict: bool = True,
        max_official_regressions: int | None = None,
        quality_weight: float = 0.0,
        max_quality_regression: float | None = None,
    ) -> None:
        if mode not in ("official", "self", "hybrid"):
            raise OperatorConfigurationError(f"Unsupported gate mode: {mode!r}")
        if not isinstance(strict, bool):
            raise OperatorConfigurationError("strict must be a boolean")
        if max_official_regressions is not None:
            is_int = isinstance(max_official_regressions, int) and not isinstance(max_official_regressions, bool)
            if not is_int or max_official_regressions < 0:
                raise OperatorConfigurationError("max_official_regressions must be a nonnegative integer or None")
        bad_q_weight = isinstance(quality_weight, bool) or not finite(quality_weight)
        if bad_q_weight or not 0.0 <= float(quality_weight) < 1.0:
            raise OperatorConfigurationError("quality_weight must be a finite float in [0.0, 1.0)")
        if max_quality_regression is not None:
            bad_q_reg = isinstance(max_quality_regression, bool) or not finite(max_quality_regression)
            if bad_q_reg or float(max_quality_regression) < 0.0:
                raise OperatorConfigurationError("max_quality_regression must be a nonnegative float or None")
        self.mode = mode
        self.strict = strict
        self.max_official_regressions = max_official_regressions
        self.quality_weight = float(quality_weight)
        self.max_quality_regression = None if max_quality_regression is None else float(max_quality_regression)

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        _ = base_dir
        from corsi.substrate.configuration import fields

        opts = fields(
            config,
            {
                "mode": "hybrid",
                "strict": True,
                "max_official_regressions": None,
                "quality_weight": 0.0,
                "max_quality_regression": None,
            },
        )
        cls(**opts)
        return opts

    def decide(self, candidate_val, parent_val, ctx):
        primary_metric = (ctx.config or {}).get("primary_metric", "native_pass")
        try:
            return admit_dataset(
                candidate_val,
                parent_val,
                ctx=ctx,
                mode=self.mode,
                primary_metric=primary_metric,
                max_official_regressions=self.max_official_regressions,
                quality_weight=self.quality_weight,
                max_quality_regression=self.max_quality_regression,
                strict=self.strict,
            )
        except ValueError as exc:
            raise OperatorConfigurationError(str(exc)) from exc
