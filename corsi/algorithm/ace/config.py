# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ACE configuration validation."""

import math

from corsi.substrate.configuration import ConfigurationError, fields, integer


def normalize_ace(config):
    result = fields(
        config,
        dict(
            mode="offline",
            num_epochs=1,
            batch_size=1,
            edit_budget=4,
            eval_steps=100,
            max_reflection_rounds=3,
            curator_frequency=1,
            playbook_token_budget=80000,
            success_threshold=1.0,
            max_evidence_chars=24000,
            seed=None,
        ),
    )
    if result["mode"] not in ("offline", "online"):
        raise ConfigurationError("mode", "Expected offline or online")
    for key in (
        "num_epochs",
        "batch_size",
        "edit_budget",
        "eval_steps",
        "max_reflection_rounds",
        "curator_frequency",
        "playbook_token_budget",
        "max_evidence_chars",
    ):
        integer(result[key], key, 1)
    if result["seed"] is not None:
        integer(result["seed"], "seed")
    else:
        result.pop("seed", None)
    if type(result["success_threshold"]) not in (int, float) or not math.isfinite(result["success_threshold"]):
        raise ConfigurationError("success_threshold", "Expected a finite threshold")
    return result


def validate_scope(config, scope):
    editable = scope.get("editable") if isinstance(scope, dict) else None
    valid = isinstance(editable, list) and len(editable) == 1
    if not valid or not isinstance(editable[0], str) or "*" in editable[0]:
        raise ConfigurationError(
            "scope.editable",
            "ACE maintains a single playbook and requires exactly 1 editable file",
        )


def prepare(config, *, operators, tasks, **requirements):
    config = normalize_ace(config)
    obj = operators["optimize"].get("config", {}).get("optimization_object", {})
    if obj.get("kind") != "instruction" or len(obj.get("paths", [])) != 1:
        raise ValueError("Native ACE requires exactly one instruction file")
    if config["max_reflection_rounds"] > 1 and any(
        not any(isinstance(t.public_input.get(k), str) for k in ("prompt", "question"))
        for t in tasks
        if t.split == "train"
    ):
        raise ValueError("ACE retries require prompt/question tasks; otherwise set max_reflection_rounds=1")
    return config, {"ace": config}, False
