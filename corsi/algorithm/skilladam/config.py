# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Configuration schema and validation for full SkillAdam integration."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from corsi.substrate.configuration import ConfigurationError, fields, integer, number, text

DEFAULT_GATE: dict[str, dict[str, float]] = {
    "correct": {"min_gain": 0.04, "max_drop": 0.04},
    "f1": {"min_gain": 0.025, "max_drop": 0.05},
}

DEFAULT_FAILURE_TYPES: list[str] = [
    "rule_missing",
    "rule_ignored",
    "rule_harmful",
    "tool_misuse",
    "verification_missing",
]

DEFAULT_STAGE0_SECTIONS: list[str] = ["Workflow", "Error Avoidance"]

DEFAULT_VENDOR_PROMPT = (
    "You are a careful assistant solving the user's task using supplied inputs, "
    "context, tools, and loaded skills. Follow the requested output format and verify results."
)

DEFAULT_METRIC_INTERPRETATION = (
    "Higher metric scores indicate better task accuracy (unless the benchmark declares "
    "minimize direction). Use scores only to interpret trajectory outcomes; never encode "
    "metric names, test answers, or scoring formulas into the skill."
)

DEFAULTS: dict[str, Any] = {
    "batch_size": 15,
    "validation_mode": "same_batch",
    "validation_batch_size": None,
    "sampling_strategy": "sequential",
    "shuffle_optimization_pool": False,
    "include_partial_final_batch": False,
    "max_iterations": 60,
    "min_iterations": 40,
    "max_failures": 10,
    "base": 4,
    "minimum": 1,
    "beta": 0.9,
    "v_max": 0.05,
    "patch_attempts": 3,
    "patch_fallback": True,
    "variance_metric": "correct",
    "gate": DEFAULT_GATE,
    "stage0_enabled": False,
    "stage0_size": 10,
    "stage0_attempts": 2,
    "stage0_max_words": 300,
    "stage0_expected_sections": DEFAULT_STAGE0_SECTIONS,
    "vendor_prompt": DEFAULT_VENDOR_PROMPT,
    "metric_interpretation": DEFAULT_METRIC_INTERPRETATION,
    "benchmark_domain_info": "",
    "failure_types": DEFAULT_FAILURE_TYPES,
    "optimizer_history_turns": 3,
    "max_evidence_chars": 24000,
    "max_trace_chars": 3000,
    "seed": None,
}

_EXPECTED_DIAGNOSE = ("corsi.algorithm.skilladam.operators.diagnose.memory", "IssueTracker")
_EXPECTED_OPTIMIZE = ("corsi.algorithm.skilladam.operators.optimize.proposal", "SkillProposal")


def _boolean(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigurationError(name, "Expected a boolean")
    return value


def _string_list(value: Any, name: str, *, min_len: int = 0) -> list[str]:
    if not isinstance(value, list):
        raise ConfigurationError(name, "Expected a list of strings")
    cleaned: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ConfigurationError(name, "Each entry must be a nonempty string")
        trimmed = item.strip()
        if trimmed not in cleaned:
            cleaned.append(trimmed)
    if len(cleaned) < min_len:
        raise ConfigurationError(name, f"Expected at least {min_len} distinct entries")
    return cleaned


def _validate_gate(raw_gate: Any) -> dict[str, dict[str, float]]:
    if not isinstance(raw_gate, dict) or not raw_gate:
        raise ConfigurationError("gate", "Expected at least one metric rule")
    normalized: dict[str, dict[str, float]] = {}
    for metric, raw_rule in raw_gate.items():
        text(metric, "gate.metric")
        rule = fields(raw_rule, {}, ("min_gain", "max_drop"))
        number(rule["min_gain"], f"gate.{metric}.min_gain", inclusive=True)
        number(rule["max_drop"], f"gate.{metric}.max_drop")
        normalized[metric] = {
            "min_gain": float(rule["min_gain"]),
            "max_drop": float(rule["max_drop"]),
        }
    return normalized


def normalize_config(config: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate and normalize SkillAdam orchestrator configuration."""
    result = fields(dict(config or {}), DEFAULTS)

    pos_int_keys = (
        "batch_size",
        "max_iterations",
        "max_failures",
        "base",
        "minimum",
        "patch_attempts",
        "stage0_size",
        "stage0_attempts",
    )
    for key in pos_int_keys:
        integer(result.get(key), key, 1)
    integer(result.get("min_iterations"), "min_iterations", 0)
    integer(result.get("optimizer_history_turns"), "optimizer_history_turns", 0)
    integer(result.get("max_evidence_chars"), "max_evidence_chars", 512)
    integer(result.get("max_trace_chars"), "max_trace_chars", 200)

    if result.get("stage0_max_words") is not None:
        integer(result.get("stage0_max_words"), "stage0_max_words", 20)

    val_mode = result.get("validation_mode")
    if val_mode not in ("same_batch", "disjoint"):
        raise ConfigurationError("validation_mode", "Expected 'same_batch' or 'disjoint'")

    val_batch_size = result.get("validation_batch_size")
    if val_batch_size is not None:
        integer(val_batch_size, "validation_batch_size", 1)
        if val_mode == "same_batch" and val_batch_size != result["batch_size"]:
            raise ConfigurationError(
                "validation_batch_size",
                "same_batch validation requires validation_batch_size == batch_size",
            )
    elif val_mode == "same_batch":
        result["validation_batch_size"] = result["batch_size"]
    else:
        result["validation_batch_size"] = result["batch_size"]

    if result.get("sampling_strategy") not in ("sequential", "random"):
        raise ConfigurationError("sampling_strategy", "Expected 'sequential' or 'random'")

    for flag_key in ("shuffle_optimization_pool", "include_partial_final_batch", "patch_fallback", "stage0_enabled"):
        result[flag_key] = _boolean(result.get(flag_key), flag_key)

    number(result.get("beta"), "beta", inclusive=True)
    number(result.get("v_max"), "v_max")
    if result["beta"] >= 1 or result["minimum"] > result["base"]:
        raise ConfigurationError("orchestrator.config", "Invalid EMA or edit budget range")
    if result["min_iterations"] > result["max_iterations"]:
        raise ConfigurationError("min_iterations", "Must not exceed max_iterations")

    text(result.get("variance_metric"), "variance_metric")
    result["gate"] = _validate_gate(result.get("gate"))
    result["stage0_expected_sections"] = _string_list(
        result.get("stage0_expected_sections"), "stage0_expected_sections", min_len=2
    )
    result["failure_types"] = _string_list(result.get("failure_types"), "failure_types", min_len=0)

    for str_key in ("vendor_prompt", "metric_interpretation"):
        text(result.get(str_key), str_key)
    if not isinstance(result.get("benchmark_domain_info"), str):
        raise ConfigurationError("benchmark_domain_info", "Expected a string")

    seed = result.get("seed")
    if seed is not None:
        integer(seed, "seed", 0)
    return result


def validate_scope(config: Mapping[str, Any], scope: Mapping[str, Any]) -> None:
    """Validate that SkillAdam only edits files inside ``skills/``."""
    editable = scope.get("editable")
    if not editable or any(not path.startswith("skills/") for path in editable):
        raise ConfigurationError("scope", "SkillAdam requires only skills/ paths to be editable")


def _matches_binding(binding: Mapping[str, Any], *, short_name: str, expected: tuple[str, str]) -> bool:
    if binding.get("use") == short_name:
        return True
    return (binding.get("module"), binding.get("name")) == expected


def prepare(config, *, tasks, evaluation_options, operators, **requirements):
    """Validate SkillAdam config, required operators, and Train/Validation task splits."""
    options = normalize_config(config)
    checks = (
        ("diagnose", "skilladam_memory", _EXPECTED_DIAGNOSE, "IssueTracker"),
        ("optimize", "skilladam_proposal", _EXPECTED_OPTIMIZE, "SkillProposal"),
    )
    for stage, short_name, expected, label in checks:
        binding = operators.get(stage)
        if not isinstance(binding, Mapping) or not _matches_binding(binding, short_name=short_name, expected=expected):
            raise ConfigurationError(f"orchestrator.operators.{stage}", f"SkillAdam requires {label}")

    train_count = sum(getattr(task, "split", None) == "train" for task in tasks)
    min_train = options["batch_size"]
    if options["validation_mode"] == "disjoint":
        min_train = options["batch_size"] + options["validation_batch_size"]
    if train_count < min_train:
        raise ConfigurationError(
            "batch_size",
            f"SkillAdam requires at least {min_train} Train tasks for mode {options['validation_mode']!r}",
        )
    if not any(getattr(task, "split", None) == "val" for task in tasks):
        raise ConfigurationError("evaluation", "SkillAdam requires a held-out baseline Validation split")
    if evaluation_options.get("repetitions", 1) != 1:
        raise ConfigurationError("evaluation.repetitions", "SkillAdam requires one evaluation per task")

    identity = {
        key: value
        for key, value in options.items()
        if key not in ("seed", "vendor_prompt", "metric_interpretation", "benchmark_domain_info")
    }
    return options, {"skilladam": identity}, False
