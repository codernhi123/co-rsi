# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Configuration and scope validation for MemEvolve."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from corsi.algorithm.memevolve.policy import (
    AGENT_CONFIG_PATH,
    ALLOWED_EVOLUTION_MODES,
    ALLOWED_SELECTION_MODES,
    DEFAULT_PARETO_WEIGHTS,
    MEMORY,
    POLICY,
    RAIL_PATH,
    STORE_PATH,
)
from corsi.contracts.models import ScopeSpec, validate_relative_path
from corsi.substrate.configuration import ConfigurationError, fields, integer
from corsi.substrate.storage.scope_guard import ScopeGuard


def _validate_float(value: object, name: str, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigurationError(name, "Expected a number")
    result = float(value)
    if not (low <= result <= high):
        raise ConfigurationError(name, f"Expected a value in [{low}, {high}]")
    return result


def _validate_bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigurationError(name, "Expected a boolean")
    return value


def _validate_pareto_weights(value: object) -> list[float]:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise ConfigurationError("pareto_weights", "Expected a 3-element list of [accuracy, tokens, elapsed] weights")
    parsed: list[float] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)) or float(item) < 0:
            raise ConfigurationError("pareto_weights", "Weights must be non-negative numbers")
        parsed.append(float(item))
    if sum(parsed) <= 0:
        raise ConfigurationError("pareto_weights", "Weights must have a positive sum")
    return parsed


def normalize_config(config: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate and normalize MemEvolve orchestrator configuration."""
    result = fields(
        dict(config or {}),
        dict(
            batch_size=4,
            candidates=3,
            finalists=2,
            resample=2,
            rounds=1,
            evolution_mode="auto",
            selection_mode="pareto",
            pareto_weights=list(DEFAULT_PARETO_WEIGHTS),
            creativity_index=0.5,
            per_candidate_analysis=True,
            clear_storage_per_round=True,
            max_fix_attempts=2,
            smoke_eval_size=0,
            validate_on_val=False,
            max_evidence_chars=24000,
            max_trace_chars=3000,
            max_memory_entries=64,
            rail_path=RAIL_PATH,
            store_path=STORE_PATH,
            agent_config_path=AGENT_CONFIG_PATH,
            seed=None,
        ),
    )
    for key, minimum in (
        ("batch_size", 1),
        ("candidates", 1),
        ("finalists", 1),
        ("resample", 0),
        ("rounds", 1),
        ("max_fix_attempts", 0),
        ("smoke_eval_size", 0),
        ("max_evidence_chars", 512),
        ("max_trace_chars", 256),
        ("max_memory_entries", 1),
    ):
        integer(result.get(key), key, minimum)

    if result["resample"] > result["batch_size"] or result["finalists"] > result["candidates"] + 1:
        raise ConfigurationError("orchestrator.config", "Invalid finalist count or resample size")
    if result["smoke_eval_size"] > result["batch_size"]:
        raise ConfigurationError("smoke_eval_size", "smoke_eval_size cannot exceed batch_size")

    if result["evolution_mode"] not in ALLOWED_EVOLUTION_MODES:
        raise ConfigurationError(
            "evolution_mode", f"Expected one of {sorted(ALLOWED_EVOLUTION_MODES)}"
        )
    if result["selection_mode"] not in ALLOWED_SELECTION_MODES:
        raise ConfigurationError(
            "selection_mode", f"Expected one of {sorted(ALLOWED_SELECTION_MODES)}"
        )
    result["pareto_weights"] = _validate_pareto_weights(result["pareto_weights"])
    result["creativity_index"] = _validate_float(result["creativity_index"], "creativity_index", 0.0, 1.0)
    for flag in ("per_candidate_analysis", "clear_storage_per_round", "validate_on_val"):
        result[flag] = _validate_bool(result[flag], flag)

    for path_key in ("rail_path", "store_path", "agent_config_path"):
        value = result.get(path_key)
        if not isinstance(value, str) or not value:
            raise ConfigurationError(path_key, "Expected a nonempty relative path")
        validate_relative_path(value)

    seed = result.get("seed")
    if seed is not None:
        integer(seed, "seed", 0)
    return result


def resolve_evolution_mode(
    config: Mapping[str, Any],
    *,
    editable: Sequence[str] | None = None,
    files: Mapping[str, Any] | None = None,
) -> str:
    """Resolve auto evolution mode into either declarative or provider_code."""
    configured = str(config.get("evolution_mode") or "auto")
    if configured != "auto":
        return configured
    if editable is not None and set(editable) == {MEMORY, POLICY}:
        return "declarative"
    if files is not None and MEMORY in files and POLICY in files:
        rail_path = str(config.get("rail_path") or RAIL_PATH)
        agent_cfg = str(config.get("agent_config_path") or AGENT_CONFIG_PATH)
        if agent_cfg not in files and rail_path not in files:
            return "declarative"
    return "provider_code"


def validate_scope(config: Mapping[str, Any], scope: Mapping[str, Any]) -> None:
    """Validate that required memory artifacts are editable under Scope."""
    editable = list(scope.get("editable") or ())
    readonly = list(scope.get("readonly") or ())
    no_access = list(scope.get("no_access") or ())
    mode = resolve_evolution_mode(config, editable=editable)
    if mode == "declarative":
        if set(editable) != {MEMORY, POLICY}:
            raise ConfigurationError("scope.editable", f"MemEvolve declarative mode requires {MEMORY} and {POLICY}")
        return
    guard = ScopeGuard(ScopeSpec(editable, readonly, no_access))
    required_paths = (
        str(config.get("rail_path") or RAIL_PATH),
        str(config.get("store_path") or STORE_PATH),
        str(config.get("agent_config_path") or AGENT_CONFIG_PATH),
    )
    missing = [path for path in required_paths if guard.resolve(path) != "editable"]
    if missing:
        raise ConfigurationError(
            "scope.editable",
            f"MemEvolve provider_code mode requires editable access to {', '.join(missing)}",
        )


def validate_loop(config: Mapping[str, Any], loop: Mapping[str, Any]) -> None:
    """Validate that loop.max_attempts covers at least one full candidate tournament."""
    if loop["max_attempts"] < config["candidates"]:
        raise ConfigurationError("loop.max_attempts", "MemEvolve requires at least one full candidate tournament")


def prepare(
    config: Mapping[str, Any] | None,
    *,
    tasks: Any,
    evaluation_options: Mapping[str, Any],
    **requirements: Any,
) -> tuple[dict[str, Any], dict[str, Any], bool]:
    """Validate dataset split sizes and evaluation options for MemEvolve."""
    options = normalize_config(config)
    train_count = sum(task.split == "train" for task in tasks)
    if train_count < 2 * options["batch_size"]:
        raise ConfigurationError("batch_size", "MemEvolve requires at least two complete Train batches")
    if not any(task.split == "val" for task in tasks):
        raise ConfigurationError("evaluation", "MemEvolve requires root Validation")
    if evaluation_options.get("repetitions", 1) != 1:
        raise ConfigurationError("evaluation.repetitions", "MemEvolve requires one execution per task")
    return options, {}, False
