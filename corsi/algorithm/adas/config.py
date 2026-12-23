# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Configuration validation and assembly checks for ADAS (Meta Agent Search)."""

from __future__ import annotations

from corsi.substrate.configuration import fields, integer

PLAN = "adas-proposal-v1"
EDIT_BASE_POLICIES = frozenset(("root", "best"))


def _boolean(value, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")
    return value


def _number(value, name: str, *, minimum: float | None = None, maximum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    numeric = float(value)
    if minimum is not None and numeric < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    if maximum is not None and numeric > maximum:
        raise ValueError(f"{name} must be <= {maximum}")
    return numeric


def _optional_text(value, name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    return value.strip()


def normalize_config(config: dict) -> dict:
    """Validate and normalize ADAS orchestrator configuration."""
    if not isinstance(config, dict):
        raise ValueError("ADAS orchestrator config must be a mapping")
    result = fields(
        config,
        dict(
            n_generation=30,
            reflection_rounds=2,
            debug_max=5,
            proposal_max_retries=3,
            min_valid_score=0.01,
            max_task_failure_rate=0.5,
            accept_low_score_on_final_debug=False,
            edit_base_policy="root",
            bootstrap_samples=2000,
            bootstrap_confidence=0.95,
            include_reference_patterns=True,
            example_task_count=1,
            domain_description="",
            initial_name="Initial Baseline Agent",
            initial_thought="Initial baseline agentic system before Meta Agent Search.",
            smoke_eval_size=0,
            smoke_min_non_empty=1,
            max_evidence_chars=60000,
            max_val_candidates=5,
            seed=None,
        ),
    )

    integer(result["n_generation"], "n_generation", 1)
    integer(result["reflection_rounds"], "reflection_rounds", 0)
    integer(result["debug_max"], "debug_max", 1)
    integer(result["proposal_max_retries"], "proposal_max_retries", 1)
    if result["min_valid_score"] is not None:
        result["min_valid_score"] = _number(result["min_valid_score"], "min_valid_score", minimum=0.0)
    result["max_task_failure_rate"] = _number(
        result["max_task_failure_rate"], "max_task_failure_rate", minimum=0.0, maximum=1.0
    )
    _boolean(result["accept_low_score_on_final_debug"], "accept_low_score_on_final_debug")
    if result["edit_base_policy"] not in EDIT_BASE_POLICIES:
        raise ValueError(f"edit_base_policy must be one of {sorted(EDIT_BASE_POLICIES)}")

    integer(result["bootstrap_samples"], "bootstrap_samples", 10)
    confidence = _number(result["bootstrap_confidence"], "bootstrap_confidence", minimum=0.0, maximum=1.0)
    if confidence <= 0.0 or confidence >= 1.0:
        raise ValueError("bootstrap_confidence must be strictly between 0 and 1")
    result["bootstrap_confidence"] = confidence

    _boolean(result["include_reference_patterns"], "include_reference_patterns")
    integer(result["example_task_count"], "example_task_count", 0)
    result["domain_description"] = _optional_text(result["domain_description"], "domain_description")
    result["initial_name"] = _optional_text(result["initial_name"], "initial_name")
    if not result["initial_name"]:
        raise ValueError("initial_name must be a non-empty string")
    result["initial_thought"] = _optional_text(result["initial_thought"], "initial_thought")
    if not result["initial_thought"]:
        raise ValueError("initial_thought must be a non-empty string")

    integer(result["smoke_eval_size"], "smoke_eval_size", 0)
    integer(result["smoke_min_non_empty"], "smoke_min_non_empty", 0)
    integer(result["max_evidence_chars"], "max_evidence_chars", 500)
    integer(result["max_val_candidates"], "max_val_candidates", 1)
    if result["seed"] is not None:
        integer(result["seed"], "seed", 0)
    return result


def validate_loop(config: dict, loop: dict) -> None:
    """Validate loop.scheduling quotas for ADAS execution."""
    from corsi.kernel.scheduling import resolve_scheduling_config

    resolved = resolve_scheduling_config(loop.get("scheduling"))
    capacity = min(resolved.search_frontier, resolved.compute_slots)
    if capacity < 1:
        raise ValueError("ADAS requires loop.scheduling capacity >= 1 (search.frontier / compute.slots)")


def prepare(config: dict, *, operators, tasks, **requirements) -> tuple[dict, dict, bool]:
    """Validate ADAS configuration and required Train/Validation splits at assembly time."""
    config = normalize_config(config)
    train_tasks = [task for task in tasks if getattr(task, "split", None) == "train"]
    val_tasks = [task for task in tasks if getattr(task, "split", None) == "val"]
    if not train_tasks:
        raise ValueError("ADAS requires non-empty train tasks")
    if not val_tasks:
        raise ValueError("ADAS requires non-empty val tasks")
    if config["smoke_eval_size"] > len(train_tasks):
        raise ValueError("smoke_eval_size cannot exceed the number of train tasks")
    if config["smoke_eval_size"] > 0 and config["smoke_min_non_empty"] > config["smoke_eval_size"]:
        raise ValueError("smoke_min_non_empty cannot exceed smoke_eval_size")
    return config, dict(search=config), True
