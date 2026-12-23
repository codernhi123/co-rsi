# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Population configuration and iteration budget."""

from corsi.substrate.configuration import ConfigurationError, fields, integer


def normalize_population(config):
    result = fields(
        config,
        dict(
            max_metric_calls=None,
            num_epochs=None,
            reflection_minibatch_size=3,
            skip_perfect_score=True,
            acceptance_criterion="strict_improvement",
            candidate_selection_strategy="pareto",
            max_evidence_chars=24000,
            seed=None,
            use_merge=False,
        ),
    )
    for key in ("max_metric_calls", "num_epochs"):
        if result[key] is not None:
            integer(result[key], key, 1)
    for key in ("reflection_minibatch_size", "max_evidence_chars"):
        integer(result[key], key, 1)
    if result["seed"] is not None:
        integer(result["seed"], "seed")
    else:
        result.pop("seed", None)
    for key in ("skip_perfect_score", "use_merge"):
        if not isinstance(result[key], bool):
            raise ConfigurationError(key, "Expected a boolean")
    if result["use_merge"]:
        raise ConfigurationError("use_merge", "System-aware merge is not supported")
    if result["acceptance_criterion"] not in ("strict_improvement", "improvement_or_equal"):
        raise ConfigurationError("acceptance_criterion", "Unknown screening criterion")
    if result["candidate_selection_strategy"] not in ("pareto", "current_best"):
        raise ConfigurationError("candidate_selection_strategy", "Unknown parent policy")
    return result


def budget(config, train_size, dev_size, repetitions=1):
    if not train_size or not dev_size:
        raise ValueError("Population search requires nonempty Train and validation tasks")
    size = min(config["reflection_minibatch_size"], train_size)
    cost = (2 * size + dev_size) * repetitions
    baseline = dev_size * repetitions
    epoch_batches = (train_size + size - train_size % size) // size
    iterations = None if config["num_epochs"] is None else config["num_epochs"] * epoch_batches
    limit = config["max_metric_calls"]
    if limit is None:
        limit = max(100, baseline + (iterations if iterations is not None else 10) * cost)
    return limit, cost, iterations


def prepare(config, *, operators, tasks, evaluation_options, **requirements):
    config = normalize_population(config)
    limit = budget(
        config,
        sum(t.split == "train" for t in tasks),
        sum(t.split == "val" for t in tasks),
        (evaluation_options or {}).get("repetitions", 1),
    )[0]
    return config, {"population": config, "effective_max_metric_calls": limit}, True
