# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SkillOpt scheduling and resource boundaries."""

import math

from corsi.substrate.configuration import ConfigurationError, fields, integer, number

PLAN = "corsi.skillopt.v1"


def normalize_config(config):
    result = fields(
        config,
        dict(
            num_epochs=4,
            batch_size=40,
            reflection_minibatch_size=8,
            edit_budget=4,
            min_edit_budget=2,
            lr_scheduler="cosine",
            merge_batch_size=8,
            seed=None,
            success_threshold=0.0,
            use_slow_update=True,
            use_meta_skill=True,
            slow_update_gate_with_selection=False,
            slow_update_samples=20,
            max_evidence_chars=None,
        ),
    )
    if "min_edit_budget" not in config:
        result["min_edit_budget"] = min(2, result["edit_budget"])
    for key in (
        "num_epochs",
        "batch_size",
        "reflection_minibatch_size",
        "edit_budget",
        "slow_update_samples",
    ):
        integer(result[key], key, 1)
    integer(result["min_edit_budget"], "min_edit_budget", 1)
    if result["min_edit_budget"] > result["edit_budget"]:
        raise ConfigurationError("min_edit_budget", "Must not exceed edit_budget")
    if result["lr_scheduler"] not in ("constant", "linear", "cosine", "autonomous"):
        raise ConfigurationError("lr_scheduler", "Expected constant, linear, cosine or autonomous")
    if result["max_evidence_chars"] is not None:
        integer(result["max_evidence_chars"], "max_evidence_chars", 1)
    integer(result["merge_batch_size"], "merge_batch_size", 2)
    if result["seed"] is not None:
        integer(result["seed"], "seed")
    else:
        result.pop("seed", None)
    number(result["success_threshold"], "success_threshold", inclusive=True)
    for key in ("use_slow_update", "use_meta_skill", "slow_update_gate_with_selection"):
        if not isinstance(result[key], bool):
            raise ConfigurationError(key, "Expected a boolean")
    return result


def edit_budget(config, step, total_steps):
    """Match upstream's one-indexed scheduler, including its first decay interval."""
    high, low, mode = config["edit_budget"], config["min_edit_budget"], config["lr_scheduler"]
    if mode == "autonomous":
        return 999
    if mode == "constant" or total_steps <= 1:
        return high
    t = min(step, total_steps) / total_steps
    value = high + (low - high) * t if mode == "linear" else low + 0.5 * (high - low) * (1 + math.cos(math.pi * t))
    return max(low, round(value))


def validate_scope(config, scope):
    if (
        scope.get("readonly")
        or not scope.get("editable")
        or any(not isinstance(path, str) or not path.startswith("skills/") for path in scope["editable"])
    ):
        raise ConfigurationError("scope", "SkillOpt observes and edits only skills/ resources")


def prepare(config, *, tasks, **requirements):
    if not all(any(task.split == split for task in tasks) for split in ("train", "val")):
        raise ValueError("SkillOpt requires nonempty Train and Validation splits")
    return normalize_config(config), {}, False
