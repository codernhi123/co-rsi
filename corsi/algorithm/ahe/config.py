# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AHE configuration validation."""

import math

from corsi.substrate.configuration import ConfigurationError, fields, integer


def normalize_ahe(config):
    result = fields(
        config,
        dict(
            target_score=1.0,
            use_debugger=True,
            debugger_max_tasks=90,
            max_evidence_chars=30000,
            select_on_validation=False,
        ),
    )
    for key in ("debugger_max_tasks", "max_evidence_chars"):
        integer(result[key], key, 1)
    if not isinstance(result["use_debugger"], bool):
        raise ConfigurationError("use_debugger", "Expected a boolean")
    if not isinstance(result["select_on_validation"], bool):
        raise ConfigurationError("select_on_validation", "Expected a boolean")
    if "select_on_validation" not in config:
        result.pop("select_on_validation")
    if type(result["target_score"]) not in (int, float) or not math.isfinite(result["target_score"]):
        raise ConfigurationError("target_score", "Expected a finite score")
    return result


def prepare(config, *, operators, tasks, model, **requirements):
    config = normalize_ahe(config)
    train_ids = [t.task_id for t in tasks if t.split == "train"]
    if not train_ids or len(set(train_ids)) != len(train_ids):
        raise ValueError("AHE requires nonempty unique Train tasks")
    if config.get("select_on_validation") and not any(t.split == "val" for t in tasks):
        raise ValueError("AHE Validation selection requires Validation tasks")
    if config["use_debugger"] and model is None:
        raise ValueError("AHE use_debugger requires a worker model")
    if operators["optimize"].get("config", {}).get("optimization_object", {}).get("kind") != "harness":
        raise ValueError("AHE requires an explicit harness optimization object")
    return config, {"ahe": config}, False


def validate_recipe(config, *, worker):
    if config["use_debugger"] and worker is None:
        raise ConfigurationError("worker", "AHE use_debugger requires a worker model")
