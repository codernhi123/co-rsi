# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Admit formal candidates within a bounded noise tolerance while enforcing hard non-regression metrics."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping

from corsi.contracts.interfaces import GateOperator
from corsi.contracts.models import Decision
from corsi.contracts.validation import OperatorConfigurationError


def _is_finite_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _validate_non_regression_metrics(raw: object) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        raise OperatorConfigurationError("non_regression_metrics must be a mapping of metric -> direction")
    normalized: dict[str, str] = {}
    for metric_name, metric_dir in raw.items():
        if not isinstance(metric_name, str) or not metric_name.strip():
            raise OperatorConfigurationError("non_regression_metrics keys must be non-empty strings")
        if metric_dir not in ("maximize", "minimize"):
            raise OperatorConfigurationError(
                f"non_regression_metrics[{metric_name!r}] must be 'maximize' or 'minimize'"
            )
        normalized[metric_name] = metric_dir
    return normalized


class NoiseTolerantGate(GateOperator):
    """Admit candidates within a bounded noise tolerance while blocking hard-metric regressions."""

    retry_safe = True

    def __init__(
        self,
        relative_tolerance: float = 0.0,
        absolute_tolerance: float = 0.0,
        non_regression_metrics: Mapping[str, str] | None = None,
    ) -> None:
        if (
            not _is_finite_number(relative_tolerance)
            or float(relative_tolerance) < 0.0
            or float(relative_tolerance) >= 1.0
        ):
            raise OperatorConfigurationError("relative_tolerance must be a finite number in [0.0, 1.0)")
        if not _is_finite_number(absolute_tolerance) or float(absolute_tolerance) < 0.0:
            raise OperatorConfigurationError("absolute_tolerance must be a finite non-negative number")
        self.relative_tolerance = float(relative_tolerance)
        self.absolute_tolerance = float(absolute_tolerance)
        self.non_regression_metrics = _validate_non_regression_metrics(
            {} if non_regression_metrics is None else non_regression_metrics
        )

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        from corsi.substrate.configuration import fields

        del base_dir
        result = fields(
            config,
            dict(
                relative_tolerance=0.0,
                absolute_tolerance=0.0,
                non_regression_metrics={},
            ),
        )
        instance = cls(**result)
        normalized = dict(
            relative_tolerance=instance.relative_tolerance,
            absolute_tolerance=instance.absolute_tolerance,
            non_regression_metrics=dict(instance.non_regression_metrics),
        )
        return normalized

    def _check_hard_metrics(
        self,
        child_metrics: Mapping[str, object],
        parent_metrics: Mapping[str, object],
    ) -> list[dict]:
        regressions: list[dict] = []
        for name, direction in sorted(self.non_regression_metrics.items()):
            child_val = child_metrics.get(name)
            parent_val = parent_metrics.get(name)
            if not _is_finite_number(child_val) or not _is_finite_number(parent_val):
                raise OperatorConfigurationError(
                    f"Hard non-regression metric {name!r} must be finite in both summaries"
                )
            c_num, p_num = float(child_val), float(parent_val)
            regressed = c_num < p_num if direction == "maximize" else c_num > p_num
            if regressed:
                regressions.append(dict(metric=name, direction=direction, parent=p_num, candidate=c_num))
        return regressions

    def decide(self, candidate_val, parent_val, ctx):
        metric = ctx.config.get("primary_metric")
        direction = ctx.config.get("direction")
        if not isinstance(metric, str) or not metric:
            raise OperatorConfigurationError("Gate requires primary_metric")
        if direction not in ("maximize", "minimize"):
            raise OperatorConfigurationError("Unknown optimization direction")
        if not all(r.get("split") == "val" and r.get("complete") for r in (candidate_val, parent_val)):
            raise OperatorConfigurationError("Gate requires complete formal summaries")
        child_metrics = candidate_val.get("metrics") or {}
        parent_metrics = parent_val.get("metrics") or {}
        child = child_metrics.get(metric)
        parent = parent_metrics.get(metric)
        if not _is_finite_number(child) or not _is_finite_number(parent):
            raise OperatorConfigurationError("Gate values must be finite")
        child_num, parent_num = float(child), float(parent)
        regressions = self._check_hard_metrics(child_metrics, parent_metrics)
        margin = abs(parent_num) * self.relative_tolerance + self.absolute_tolerance
        primary_ok = child_num >= parent_num - margin if direction == "maximize" else child_num <= parent_num + margin
        accepted = primary_ok and not regressions
        return Decision(
            accepted,
            json.dumps(
                dict(
                    metric=metric,
                    direction=direction,
                    parent=parent_num,
                    candidate=child_num,
                    margin=margin,
                    primary_ok=primary_ok,
                    hard_regressions=regressions,
                    accepted=accepted,
                ),
                sort_keys=True,
            ),
        )
