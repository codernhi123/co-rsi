# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Paired scoring and adaptive edit limits."""

from statistics import variance

from corsi.substrate.configuration import ConfigurationError


def budget(ema, config):
    ratio = min(1, max(0, ema / config.get("v_max")))
    return max(config.get("minimum"), round(config.get("base") * (1 - ratio)))


def validate_metrics(definitions, config):
    required = {config["variance_metric"], *config["gate"]}
    missing = required - definitions.keys()
    if missing:
        raise ConfigurationError("orchestrator.config", f"SkillAdam requires benchmark metrics: {sorted(missing)}")


def paired(before, after, metric):
    def scores(report):
        result = {(row["task_id"], row["repetition"]): row["scores"] for row in report["items"]}
        if len(result) != len(report["items"]):
            raise ValueError("SkillAdam received duplicate evaluation rows")
        return result

    left, right = scores(before), scores(after)
    if before["conditions"] != after["conditions"] or not left or left.keys() != right.keys():
        raise ValueError("SkillAdam requires paired task and repetition scores")
    return [right[key][metric] - row[metric] for key, row in left.items()]


def verdict(before, after, ema, config):
    definitions = before["conditions"]["metrics"]
    validate_metrics(definitions, config)
    deltas = paired(before, after, config["variance_metric"])
    spread = variance(deltas) if len(deltas) > 1 else 0
    beta = config.get("beta")
    gains = {
        metric: (after["metrics"][metric] - before["metrics"][metric])
        * (1 if definitions[metric]["direction"] == "maximize" else -1)
        for metric in config["gate"]
    }
    accepted = any(gains.get(key) >= rule["min_gain"] - 1e-12 for key, rule in config["gate"].items()) and all(
        gains.get(key) > -rule["max_drop"] + 1e-12 for key, rule in config["gate"].items()
    )
    return accepted, beta * ema + (1 - beta) * spread, gains
