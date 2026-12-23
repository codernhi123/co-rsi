# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""RRSI search and loop configuration."""

import math
import re

from corsi.substrate.configuration import ConfigurationError, fields, integer, number, text


def normalize_search(value, max_attempts=None):
    config = fields(
        value,
        dict(
            algorithm="rrsi",
            candidates_per_round=2,
            min_edits=1,
            max_edits=4,
            noise_band=None,
            noise_note="",
            calibration_repeats=3,
            calibration_z=2.0,
            beta0=0.10,
            beta1=40.0,
            w_s=100.0,
            w_c=15.0,
            w_n=0.0,
            stall_window=3,
            prune_window=4,
            exploration_slots=1,
            cost_metric="tokens",
            score_min=0.0,
            score_max=1.0,
            components={"prompt": ["prompts/**"]},
            structural_components=[],
        ),
        ("feedback_scope",),
    )
    if config["algorithm"] != "rrsi":
        raise ConfigurationError("algorithm", "Only the optional rrsi policy is supported")
    if config["feedback_scope"] == "gate_aggregates":
        config["feedback_scope"] = "val_aggregates"
    if config["feedback_scope"] != "val_aggregates":
        raise ConfigurationError("feedback_scope", "RRSI requires explicit val_aggregates feedback")
    for key in (
        "candidates_per_round",
        "min_edits",
        "max_edits",
        "calibration_repeats",
        "stall_window",
        "prune_window",
    ):
        integer(config[key], key, 1)
    integer(config["exploration_slots"], "exploration_slots", 0)
    if config["min_edits"] > config["max_edits"]:
        raise ConfigurationError("min_edits", "min_edits must not exceed max_edits")
    if config["exploration_slots"] > config["candidates_per_round"]:
        raise ConfigurationError("exploration_slots", "Too many reserved candidate slots")
    if max_attempts is not None:
        if type(max_attempts) is not int or max_attempts <= 0:
            raise ConfigurationError("max_attempts", "RRSI requires a positive max_attempts round limit")
    for key in ("beta0", "beta1", "w_s", "w_c", "w_n"):
        number(config[key], key, 0, inclusive=True)
    number(config["calibration_z"], "calibration_z")
    if config["noise_band"] is None:
        if config["calibration_repeats"] < 2:
            raise ConfigurationError("calibration_repeats", "At least two base evaluations required")
    else:
        number(config["noise_band"], "noise_band", 0, inclusive=True)
        text(config["noise_note"], "noise_note")
    for key in ("score_min", "score_max"):
        if type(config[key]) not in (int, float) or not math.isfinite(config[key]):
            raise ConfigurationError(key, "Expected a finite score bound")
    if config["score_max"] <= config["score_min"]:
        raise ConfigurationError("score_max", "Score range must be positive")
    text(config["cost_metric"], "cost_metric")
    components = config["components"]
    if not isinstance(components, dict) or not components:
        raise ConfigurationError("components", "A component-to-path mapping is required")
    for component, paths in components.items():
        if not isinstance(component, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", component):
            raise ConfigurationError("components", "Invalid component name")
        if (
            not isinstance(paths, list)
            or not paths
            or any(
                not isinstance(p, str) or not p or p.startswith("/") or "\\" in p or ".." in p.split("/") for p in paths
            )
        ):
            raise ConfigurationError("components", "Expected portable nonempty path patterns")
    structural = config["structural_components"]
    if not isinstance(structural, list) or any(not isinstance(c, str) for c in structural):
        raise ConfigurationError("structural_components", "Expected unique declared components")
    unique_components = set(structural)
    if len(unique_components) != len(structural) or not unique_components <= components.keys():
        raise ConfigurationError("structural_components", "Expected unique declared components")
    return config


def normalize_config(config):
    return normalize_search(config)


def validate_loop(config, loop):
    normalize_search(config, loop["max_attempts"])
