# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Configuration validation and assembly checks for ModularRSI."""

from __future__ import annotations

from corsi.substrate.configuration import fields, integer


def _boolean(value, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")
    return value


def _number(value, name: str, *, minimum: float | None = None, maximum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    result = float(value)
    if minimum is not None and result < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    if maximum is not None and result > maximum:
        raise ValueError(f"{name} must be <= {maximum}")
    return result


def _normalize_modules(raw) -> dict[str, list[str]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("modules must be a mapping of module_name -> list of path patterns")
    normalized: dict[str, list[str]] = {}
    for mod_name, paths in raw.items():
        if not isinstance(mod_name, str) or not mod_name.strip():
            raise ValueError("module names must be non-empty strings")
        if not isinstance(paths, (list, tuple)) or not paths:
            raise ValueError(f"modules.{mod_name} must be a non-empty list of path patterns")
        cleaned: list[str] = []
        for entry in paths:
            if not isinstance(entry, str) or not entry.strip():
                raise ValueError(f"modules.{mod_name} entries must be non-empty strings")
            cleaned.append(entry.strip())
        normalized[mod_name.strip()] = cleaned
    return normalized


def normalize_config(config: dict) -> dict:
    """Validate and normalize ModularRSI orchestrator configuration."""
    if not isinstance(config, dict):
        raise ValueError("ModularRSI orchestrator config must be a mapping")
    result = fields(
        config,
        dict(
            epochs=3,
            batch_size=10,
            k_rollouts=3,
            max_lanes=2,
            locked_module=None,
            modules={},
            enable_cross_module_integration=True,
            integration_epochs=1,
            enable_function_merge=True,
            function_merge_interval=0,
            pass_threshold=1.0,
            wasteful_episodes=30,
            wasteful_repeat_ratio=0.5,
            stuck_n=3,
            cooldown_m=2,
            enable_efficiency_analysis=True,
            enable_trajectory_memory=True,
            enable_program_check=True,
            enable_diff_review=True,
            enable_execution_validation=True,
            execution_val_samples=2,
            max_impl_retries=2,
            max_gate_repairs=2,
            novelty_first=False,
            enable_confirm_rollback=True,
            confirm_min_shared=3,
            confirm_margin=0.34,
            validate_on_val=True,
            shuffle_tasks=True,
            seed=None,
            analyzer_max_attempts=3,
            max_evidence_chars=24000,
            max_trace_chars=3000,
        ),
    )

    integer(result["epochs"], "epochs", 1)
    integer(result["batch_size"], "batch_size", 1)
    integer(result["k_rollouts"], "k_rollouts", 1)
    integer(result["max_lanes"], "max_lanes", 1)
    if result["max_lanes"] > 2:
        raise ValueError("max_lanes must be 1 or 2 (incumbent and novelty lanes)")

    locked = result["locked_module"]
    if locked is not None:
        if not isinstance(locked, str) or not locked.strip():
            raise ValueError("locked_module must be a non-empty string or null")
        result["locked_module"] = locked.strip()

    result["modules"] = _normalize_modules(result["modules"])
    if result["locked_module"] is not None and result["modules"]:
        if result["locked_module"] not in result["modules"]:
            raise ValueError(
                f"locked_module {result['locked_module']!r} must exist in declared modules "
                f"{sorted(result['modules'])}"
            )

    integer(result["integration_epochs"], "integration_epochs", 1)
    integer(result["function_merge_interval"], "function_merge_interval", 0)
    result["pass_threshold"] = _number(result["pass_threshold"], "pass_threshold")
    integer(result["wasteful_episodes"], "wasteful_episodes", 1)
    result["wasteful_repeat_ratio"] = _number(
        result["wasteful_repeat_ratio"],
        "wasteful_repeat_ratio",
        minimum=0.0,
        maximum=1.0,
    )
    integer(result["stuck_n"], "stuck_n", 1)
    integer(result["cooldown_m"], "cooldown_m", 1)
    integer(result["execution_val_samples"], "execution_val_samples", 1)
    integer(result["max_impl_retries"], "max_impl_retries", 1)
    integer(result["max_gate_repairs"], "max_gate_repairs", 0)
    integer(result["confirm_min_shared"], "confirm_min_shared", 1)
    result["confirm_margin"] = _number(result["confirm_margin"], "confirm_margin", minimum=0.0, maximum=1.0)
    if result["seed"] is not None:
        integer(result["seed"], "seed", 0)
    integer(result["analyzer_max_attempts"], "analyzer_max_attempts", 1)
    integer(result["max_evidence_chars"], "max_evidence_chars", 500)
    integer(result["max_trace_chars"], "max_trace_chars", 200)

    bool_flags = (
        "enable_cross_module_integration",
        "enable_function_merge",
        "enable_efficiency_analysis",
        "enable_trajectory_memory",
        "enable_program_check",
        "enable_diff_review",
        "enable_execution_validation",
        "novelty_first",
        "enable_confirm_rollback",
        "validate_on_val",
        "shuffle_tasks",
    )
    for flag in bool_flags:
        _boolean(result[flag], flag)

    return result


def validate_loop(config: dict, loop: dict) -> None:
    """Ensure loop.scheduling accommodates ModularRSI's configured parallel lanes."""
    needed = config["max_lanes"]
    if needed > 1:
        from corsi.kernel.scheduling import resolve_scheduling_config

        resolved = resolve_scheduling_config(loop.get("scheduling"))
        capacity = min(resolved.search_frontier, resolved.compute_slots)
        if capacity < needed:
            raise ValueError(
                "ModularRSI max_lanes exceeds loop.scheduling capacity "
                "(search.frontier / compute.slots)"
            )


def prepare(config: dict, *, operators, tasks, **requirements) -> tuple[dict, dict, bool]:
    """Validate ModularRSI configuration and required Train/Validation splits at assembly time."""
    config = normalize_config(config)
    train_tasks = [task for task in tasks if getattr(task, "split", None) == "train"]
    val_tasks = [task for task in tasks if getattr(task, "split", None) == "val"]
    if not train_tasks:
        raise ValueError("ModularRSI requires a non-empty Train task split")
    if config["validate_on_val"] and not val_tasks:
        raise ValueError("ModularRSI requires a non-empty Validation task split when validate_on_val is true")
    return config, dict(search=config), True
