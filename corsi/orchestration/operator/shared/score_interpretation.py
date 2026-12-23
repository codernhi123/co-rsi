# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Metric and success rules shared by effect/cost operator strategies."""

import math

from corsi.contracts.validation import InvalidOperatorOutput
from corsi.substrate.configuration import ConfigurationError, number


def finite(value, name):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise InvalidOperatorOutput(f"Missing or nonfinite {name}")
    return value


def fraction(value, name):
    number(value, name, 0, inclusive=True)
    if value > 1:
        raise ConfigurationError(name, "Expected a value between zero and one")
    return value


def direction(ctx):
    value = ctx.config.get("direction")
    if value not in ("maximize", "minimize"):
        raise InvalidOperatorOutput("Primary metric direction is required")
    return 1 if value == "maximize" else -1


def gain(candidate, parent, ctx):
    metric = ctx.config.get("primary_metric")
    return direction(ctx) * (
        finite(candidate["metrics"].get(metric), metric) - finite(parent["metrics"].get(metric), metric)
    )


def cost(metrics, definitions, name):
    definition = definitions.get(name, {})
    if definition.get("direction") != "minimize" or not definition.get("unit"):
        raise InvalidOperatorOutput("Cost requires a declared minimize metric with a unit")
    value = finite(metrics.get(name), name)
    if value < 0:
        raise InvalidOperatorOutput("Cost must be nonnegative")
    return value, definition["unit"]


def solved(report, metric, threshold, sign):
    result = {}
    for item in report["items"]:
        success = item["status"] == "graded" and sign * finite(item["scores"].get(metric), metric) >= sign * threshold
        result[item["task_id"]] = result.get(item["task_id"], True) and success
    return {task for task, success in result.items() if success}
