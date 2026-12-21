# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Configuration normalization and startup preparation checks for AutoSaddler."""

from __future__ import annotations

from typing import Any

from corsi.substrate.configuration import fields, integer

_TASK_SELECTION_POLICIES = frozenset({"epoch_shuffled", "fixed"})
_ACCEPTANCE_POLICIES = frozenset({"matched_valid_strict_improvement"})
_DEVELOPMENT_POLICIES = frozenset({"full_on_accept", "never"})
_RANKING_POLICIES = frozenset({"mean_development_score"})

DEFAULTS: dict[str, Any] = {
    "max_iterations": 6,
    "max_rollouts": None,
    "task_selection": "epoch_shuffled",
    "batch_size": 3,
    "capability_phase_iterations": None,
    "capability_phase_epochs": 1,
    "acceptance_policy": "matched_valid_strict_improvement",
    "development_policy": "full_on_accept",
    "ranking_policy": "mean_development_score",
    "pass_threshold": 1.0,
    "enable_reflection": True,
    "enable_composition": True,
    "skip_evolve_when_single_parent": True,
    "enforce_steering_scope": False,
    "steering_forbidden_extensions": [".py"],
    "anti_cheating": True,
    "verify_python_syntax": True,
    "verify_json_and_hooks": True,
    "session_retries": 2,
    "max_evidence_chars": 24000,
    "max_trace_chars": 3000,
    "max_diff_chars": 4000,
    "primary_metric": None,
    "seed": None,
}


def _check_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")
    return value


def _check_choice(value: Any, name: str, allowed: frozenset[str]) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"{name} must be one of {sorted(allowed)}")
    return value


def _check_extensions(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        raise ValueError("steering_forbidden_extensions must be a list of file extensions")
    cleaned: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip() or not item.startswith("."):
            raise ValueError("steering_forbidden_extensions entries must start with '.'")
        cleaned.append(item.strip().lower())
    return list(dict.fromkeys(cleaned))


def normalize_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Validate and normalize AutoSaddler orchestrator configuration."""
    cfg = fields(raw, DEFAULTS)

    integer(cfg.get("max_iterations"), "max_iterations", 1)
    if cfg.get("max_rollouts") is not None:
        integer(cfg.get("max_rollouts"), "max_rollouts", 1)
    integer(cfg.get("batch_size"), "batch_size", 1)
    if cfg.get("capability_phase_iterations") is not None:
        integer(cfg.get("capability_phase_iterations"), "capability_phase_iterations", 0)
    integer(cfg.get("capability_phase_epochs"), "capability_phase_epochs", 0)
    integer(cfg.get("session_retries"), "session_retries", 0)
    integer(cfg.get("max_evidence_chars"), "max_evidence_chars", 1000)
    integer(cfg.get("max_trace_chars"), "max_trace_chars", 200)
    integer(cfg.get("max_diff_chars"), "max_diff_chars", 500)

    if cfg.get("seed") is not None:
        integer(cfg.get("seed"), "seed", 0)

    _check_choice(cfg.get("task_selection"), "task_selection", _TASK_SELECTION_POLICIES)
    _check_choice(cfg.get("acceptance_policy"), "acceptance_policy", _ACCEPTANCE_POLICIES)
    _check_choice(cfg.get("development_policy"), "development_policy", _DEVELOPMENT_POLICIES)
    _check_choice(cfg.get("ranking_policy"), "ranking_policy", _RANKING_POLICIES)

    threshold = cfg.get("pass_threshold")
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not (0.0 < float(threshold) <= 1.0):
        raise ValueError("pass_threshold must be a number in (0, 1]")
    cfg["pass_threshold"] = float(threshold)

    for bool_key in (
        "enable_reflection",
        "enable_composition",
        "skip_evolve_when_single_parent",
        "enforce_steering_scope",
        "anti_cheating",
        "verify_python_syntax",
        "verify_json_and_hooks",
    ):
        _check_bool(cfg.get(bool_key), bool_key)

    cfg["steering_forbidden_extensions"] = _check_extensions(cfg.get("steering_forbidden_extensions"))

    primary_metric = cfg.get("primary_metric")
    if primary_metric is not None and (not isinstance(primary_metric, str) or not primary_metric.strip()):
        raise ValueError("primary_metric must be null or a nonempty string")

    return cfg


def prepare(
    config: dict[str, Any],
    *,
    operators: Any,
    tasks: Any,
    **requirements: Any,
) -> tuple[dict[str, Any], dict[str, Any], bool]:
    """Validate AutoSaddler configuration and required Train/Validation splits at assembly time."""
    del operators, requirements
    normalized = normalize_config(config)
    train_tasks = [t for t in tasks if getattr(t, "split", None) == "train"]
    val_tasks = [t for t in tasks if getattr(t, "split", None) == "val"]
    if not train_tasks:
        raise ValueError("AutoSaddler requires at least one Train task")
    if normalized.get("development_policy", "full_on_accept") == "full_on_accept" and not val_tasks:
        raise ValueError("AutoSaddler requires at least one Validation task when development_policy='full_on_accept'")
    return normalized, {"search": normalized}, True
