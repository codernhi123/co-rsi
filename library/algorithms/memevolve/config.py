# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Recipe parameters for the offline tournament."""

from corsi.substrate.configuration import ConfigurationError, fields, integer
from library.algorithms.memevolve.policy import MEMORY, POLICY


def normalize_config(config):
    result = fields(config, dict(batch_size=4, candidates=3, finalists=2, resample=2, rounds=1))
    for key, value in result.items():
        integer(value, key, 0 if key == "resample" else 1)
    if result.get("resample") > result.get("batch_size") or result.get("finalists") > result.get("candidates") + 1:
        raise ConfigurationError("orchestrator.config", "Invalid finalist count or resample size")
    return result


def validate_scope(config, scope):
    if set(scope.get("editable", ())) != {MEMORY, POLICY}:
        raise ConfigurationError("scope.editable", f"MemEvolve requires exactly {MEMORY} and {POLICY}")


def validate_loop(config, loop):
    if loop["max_attempts"] < config["candidates"]:
        raise ConfigurationError("loop.max_attempts", "MemEvolve requires at least one full candidate tournament")


def prepare(config, *, tasks, evaluation_options, **requirements):
    options = normalize_config(config)
    if sum(task.split == "train" for task in tasks) < 2 * options.get("batch_size"):
        raise ConfigurationError("batch_size", "MemEvolve requires two complete Train batches")
    if not any(task.split == "val" for task in tasks):
        raise ConfigurationError("evaluation", "MemEvolve requires root Validation")
    if evaluation_options.get("repetitions", 1) != 1:
        raise ConfigurationError("evaluation.repetitions", "MemEvolve requires one execution per task")
    return options, {}, False
