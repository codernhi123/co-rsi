"""Frozen paired cluster bootstrap; one task, not one repeated call, is a unit."""

import math
import random

from .checks import finite


def validate(config):
    fields = {"method", "confidence", "min_tasks", "repetitions", "resamples", "seed"}
    if not isinstance(config, dict) or set(config) != fields or config["method"] != "paired_bootstrap":
        raise ValueError("Declare paired bootstrap policy completely")
    if not finite(config["confidence"]) or not 0.8 <= config["confidence"] < 1:
        raise ValueError("Confidence must be in [0.8,1)")
    for key, low, high in [("min_tasks", 5, 100000), ("repetitions", 1, 10000), ("resamples", 1000, 20000)]:
        if not (isinstance(config[key], int) and not isinstance(config[key], bool)) or not low <= config[key] <= high:
            raise ValueError("Invalid statistical " + key)
    if not (isinstance(config["seed"], int) and not isinstance(config["seed"], bool)):
        raise ValueError("Frozen bootstrap seed required")


def compare(parent, candidate, metric, direction, config):
    validate(config)

    def collect(report):
        items = report.get("items")
        out = {}
        if not isinstance(items, list) or not items:
            raise ValueError("Per-task formal results required")
        for item in items:
            key = (item["task_id"], item["repetition"])
            if not isinstance(key[0], str) or not (isinstance(key[1], int) and (not isinstance(key[1], bool))):
                raise ValueError("Invalid or duplicate paired measurement")
            if key[1] < 0 or key in out:
                raise ValueError("Invalid or duplicate paired measurement")
            if item["status"] != "graded" or not finite(item["scores"].get(metric)):
                raise ValueError("Invalid or duplicate paired measurement")
            out[key] = item["scores"][metric]
        return out

    try:
        p, c = collect(parent), collect(candidate)
        if p.keys() != c.keys():
            raise ValueError("Paired task/repetition sets differ")
        tasks = sorted({k[0] for k in p})
        if len(tasks) * config["resamples"] > 2_000_000:
            raise ValueError("Bootstrap computation budget exceeded")
        if len(tasks) < config["min_tasks"]:
            raise ValueError("Insufficient independent tasks")
        differences = []
        for task in tasks:
            reps = sorted(k[1] for k in p if k[0] == task)
            if reps != list(range(config["repetitions"])):
                raise ValueError("Repetition coverage differs from frozen policy")
            values = [(c[task, r] - p[task, r]) * (1 if direction == "maximize" else -1) for r in reps]
            differences.append(math.fsum(values) / len(values))
        if not all(finite(x) for x in differences):
            raise ValueError("Nonfinite paired difference")
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        return dict(status="insufficient", reason=str(exc))
    rng = random.Random(config["seed"])
    n = len(differences)
    draws = sorted(math.fsum(rng.choices(differences, k=n)) / n for _ in range(config["resamples"]))
    tail = (1 - config["confidence"]) / 2
    low = draws[math.floor(tail * (len(draws) - 1))]
    high = draws[math.ceil((1 - tail) * (len(draws) - 1))]
    return dict(
        status="ok",
        method=config["method"],
        unit="task_mean_over_repetitions",
        tasks=n,
        repetitions=config["repetitions"],
        mean_difference=math.fsum(differences) / n,
        lower=low,
        upper=high,
        confidence=config["confidence"],
        resamples=config["resamples"],
        seed=config["seed"],
        assumption=(
            "Independent representative tasks; approximate bootstrap interval, no "
            "optional stopping or population generalization from tuned tasks"
        ),
    )
