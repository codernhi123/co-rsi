# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Configuration validation and preparation for Meta-Harness."""

from corsi.substrate.configuration import fields, integer

PARENT_SELECTIONS = frozenset(("best_frontier", "pareto_sample", "latest", "root"))
PARETO_MODES = frozenset(("accuracy_cost", "single"))
INFO_MODES = frozenset(("full", "scores_plus_summary", "scores_only"))
VAL_SELECTION_RULES = frozenset(("best_score", "pareto_best_score"))
DOMAIN_PROFILES = frozenset(("general", "text_classification", "terminal_bench"))


def _boolean(value, name):
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")
    return value


def normalize_config(config):
    """Validate and normalize Meta-Harness orchestrator settings."""
    if not isinstance(config, dict):
        raise ValueError("Meta-Harness orchestrator config must be a mapping")
    result = fields(
        config,
        dict(
            candidates_per_iteration=2,
            max_workers=1,
            parent_selection="best_frontier",
            pareto_mode="accuracy_cost",
            proposer_info_mode="full",
            domain_profile="general",
            smoke_eval_size=0,
            smoke_min_non_empty=1,
            enable_post_eval_reports=True,
            anti_parameter_tuning=True,
            anti_overfitting=True,
            diagnose_max_attempts=3,
            seed=None,
            max_evidence_chars=30000,
            max_traces_per_candidate=16,
            max_trace_chars=4000,
            max_val_candidates=5,
            val_selection_rule="best_score",
        ),
    )
    integer(result["candidates_per_iteration"], "candidates_per_iteration", 1)
    integer(result["max_workers"], "max_workers", 1)
    integer(result["smoke_eval_size"], "smoke_eval_size", 0)
    integer(result["smoke_min_non_empty"], "smoke_min_non_empty", 0)
    integer(result["diagnose_max_attempts"], "diagnose_max_attempts", 1)
    if result["seed"] is not None:
        integer(result["seed"], "seed", 0)
    else:
        result.pop("seed", None)
    integer(result["max_evidence_chars"], "max_evidence_chars", 500)
    integer(result["max_traces_per_candidate"], "max_traces_per_candidate", 1)
    integer(result["max_trace_chars"], "max_trace_chars", 200)
    integer(result["max_val_candidates"], "max_val_candidates", 1)
    if result["parent_selection"] not in PARENT_SELECTIONS:
        raise ValueError(f"parent_selection must be one of {sorted(PARENT_SELECTIONS)}")
    if result["pareto_mode"] not in PARETO_MODES:
        raise ValueError(f"pareto_mode must be one of {sorted(PARETO_MODES)}")
    if result["proposer_info_mode"] not in INFO_MODES:
        raise ValueError(f"proposer_info_mode must be one of {sorted(INFO_MODES)}")
    if result["domain_profile"] not in DOMAIN_PROFILES:
        raise ValueError(f"domain_profile must be one of {sorted(DOMAIN_PROFILES)}")
    if result["val_selection_rule"] not in VAL_SELECTION_RULES:
        raise ValueError(f"val_selection_rule must be one of {sorted(VAL_SELECTION_RULES)}")
    for flag in ("enable_post_eval_reports", "anti_parameter_tuning", "anti_overfitting"):
        _boolean(result[flag], flag)
    return result


def validate_loop(config, loop):
    """Ensure loop scheduling accommodates configured Meta-Harness parallelism."""
    needed = config["max_workers"]
    if needed > 1:
        from corsi.kernel.scheduling import resolve_scheduling_config

        resolved = resolve_scheduling_config(loop.get("scheduling"))
        capacity = min(resolved.search_frontier, resolved.compute_slots)
        if capacity < needed:
            raise ValueError(
                "Meta-Harness max_workers exceeds loop.scheduling capacity "
                "(search.frontier / compute.slots)"
            )


def prepare(config, *, operators, tasks, **requirements):
    """Validate orchestrator config and split requirements at assembly time."""
    config = normalize_config(config)
    train_tasks = [task for task in tasks if getattr(task, "split", None) == "train"]
    val_tasks = [task for task in tasks if getattr(task, "split", None) == "val"]
    if not train_tasks:
        raise ValueError("Meta-Harness requires non-empty train tasks")
    if not val_tasks:
        raise ValueError("Meta-Harness requires non-empty val tasks")
    if config["smoke_eval_size"] > len(train_tasks):
        raise ValueError("smoke_eval_size cannot exceed the number of train tasks")
    if config["smoke_eval_size"] > 0 and config["smoke_min_non_empty"] > config["smoke_eval_size"]:
        raise ValueError("smoke_min_non_empty cannot exceed smoke_eval_size")
    return config, dict(search=config), True
