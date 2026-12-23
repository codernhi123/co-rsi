# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Configuration validation and assembly checks for Arbor."""

from __future__ import annotations

from corsi.substrate.configuration import fields, integer

MERGE_THRESHOLD_MODES = frozenset(("absolute", "relative"))


def _boolean(value, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")
    return value


def _non_negative_number(value, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ValueError(f"{name} must be a non-negative number")
    return float(value)


def normalize_config(config: dict) -> dict:
    """Validate and normalize Arbor orchestrator configuration."""
    if not isinstance(config, dict):
        raise ValueError("Arbor orchestrator config must be a mapping")
    result = fields(
        config,
        dict(
            max_cycles=20,
            max_tree_depth=2,
            branching_factor=3,
            max_workers=1,
            merge_threshold=0.05,
            merge_threshold_mode="absolute",
            skills_enabled=True,
            enable_insight_propagation=True,
            flat_tree_mode=False,
            max_retries=3,
            smoke_eval_size=0,
            smoke_min_non_empty=1,
            coordinator_max_attempts=3,
            convergence_enabled=True,
            convergence_min_experiments=4,
            convergence_window_size=5,
            convergence_improvement_threshold=0.001,
            convergence_parent_exhaustion_count=3,
            convergence_warn_after=3,
            convergence_force_after=5,
            convergence_stop_after=8,
            seed=None,
            max_evidence_chars=24000,
            max_traces_per_candidate=12,
            max_trace_chars=3000,
        ),
    )

    integer(result["max_cycles"], "max_cycles", 1)
    if result["max_tree_depth"] is not None:
        integer(result["max_tree_depth"], "max_tree_depth", 1)
    integer(result["branching_factor"], "branching_factor", 1)
    integer(result["max_workers"], "max_workers", 1)
    result["merge_threshold"] = _non_negative_number(result["merge_threshold"], "merge_threshold")
    if result["merge_threshold_mode"] not in MERGE_THRESHOLD_MODES:
        raise ValueError(f"merge_threshold_mode must be one of {sorted(MERGE_THRESHOLD_MODES)}")

    for flag in ("skills_enabled", "enable_insight_propagation", "flat_tree_mode", "convergence_enabled"):
        _boolean(result[flag], flag)

    integer(result["max_retries"], "max_retries", 0)
    integer(result["smoke_eval_size"], "smoke_eval_size", 0)
    integer(result["smoke_min_non_empty"], "smoke_min_non_empty", 0)
    integer(result["coordinator_max_attempts"], "coordinator_max_attempts", 1)

    integer(result["convergence_min_experiments"], "convergence_min_experiments", 1)
    integer(result["convergence_window_size"], "convergence_window_size", 1)
    result["convergence_improvement_threshold"] = _non_negative_number(
        result["convergence_improvement_threshold"],
        "convergence_improvement_threshold",
    )
    integer(result["convergence_parent_exhaustion_count"], "convergence_parent_exhaustion_count", 1)
    integer(result["convergence_warn_after"], "convergence_warn_after", 1)
    integer(result["convergence_force_after"], "convergence_force_after", 1)
    integer(result["convergence_stop_after"], "convergence_stop_after", 1)
    if result["convergence_warn_after"] > result["convergence_force_after"]:
        raise ValueError("convergence_warn_after cannot exceed convergence_force_after")
    if result["convergence_force_after"] > result["convergence_stop_after"]:
        raise ValueError("convergence_force_after cannot exceed convergence_stop_after")

    if result["seed"] is not None:
        integer(result["seed"], "seed", 0)
    integer(result["max_evidence_chars"], "max_evidence_chars", 500)
    integer(result["max_traces_per_candidate"], "max_traces_per_candidate", 1)
    integer(result["max_trace_chars"], "max_trace_chars", 200)

    if result["flat_tree_mode"]:
        result["max_tree_depth"] = 1

    return result


def validate_loop(config: dict, loop: dict) -> None:
    """Ensure loop.scheduling accommodates Arbor's configured parallel executor slots."""
    needed = config["max_workers"]
    if needed > 1:
        from corsi.kernel.scheduling import resolve_scheduling_config

        resolved = resolve_scheduling_config(loop.get("scheduling"))
        capacity = min(resolved.search_frontier, resolved.compute_slots)
        if capacity < needed:
            raise ValueError(
                "Arbor max_workers exceeds loop.scheduling capacity "
                "(search.frontier / compute.slots)"
            )


def prepare(config: dict, *, operators, tasks, **requirements) -> dict:
    """Validate Arbor configuration and required Train/Validation splits at assembly time."""
    config = normalize_config(config)
    train_tasks = [task for task in tasks if getattr(task, "split", None) == "train"]
    val_tasks = [task for task in tasks if getattr(task, "split", None) == "val"]
    if not train_tasks:
        raise ValueError("Arbor requires non-empty train tasks")
    if not val_tasks:
        raise ValueError("Arbor requires non-empty val tasks")
    if config["smoke_eval_size"] > len(train_tasks):
        raise ValueError("smoke_eval_size cannot exceed the number of train tasks")
    if config["smoke_eval_size"] > 0 and config["smoke_min_non_empty"] > config["smoke_eval_size"]:
        raise ValueError("smoke_min_non_empty cannot exceed smoke_eval_size")
    return config, dict(search=config), True
