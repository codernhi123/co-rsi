# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""HGM Recipe parameters."""

from corsi.substrate.configuration import ConfigurationError, fields, integer, number


def normalize_config(config):
    result = fields(config, dict(alpha=0.6, max_task_evals=40, max_pending=2,
                                 n_pseudo_descendant_evals=10000, eval_random_level=1.0))
    prefix = "orchestrator.config."
    for name in ("alpha", "eval_random_level"):
        if number(result[name], prefix + name, inclusive=name == "eval_random_level") > 1:
            raise ConfigurationError(prefix + name, "Must be at most 1")
    for name in ("max_task_evals", "max_pending", "n_pseudo_descendant_evals"):
        integer(result[name], prefix + name, minimum=1)
    return result


def prepare(config, *, tasks, **requirements):
    if not any(task.split == "train" for task in tasks):
        raise ValueError("HGM requires a nonempty Train split")
    return normalize_config(config), {}, False
