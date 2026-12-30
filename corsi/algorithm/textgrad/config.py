# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Configuration validation and startup preparation checks for TextGrad."""

from __future__ import annotations

from corsi.substrate.configuration import fields, integer, number, text

PLAN = "textgrad_gradients_v1"
GRADIENT_REDUCTIONS = frozenset(("sum", "mean"))
DEFAULT_ROLE_DESCRIPTION = (
    "structured system prompt to a somewhat capable language model "
    "that specifies the behavior and strategies for the task"
)
DEFAULT_VARIABLE_TAGS = ("<IMPROVED_VARIABLE>", "</IMPROVED_VARIABLE>")


def _boolean(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")
    return value


def _string_list(value: object, name: str) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{name} must be a list of non-empty strings")
    cleaned: list[str] = []
    for idx, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{name}[{idx}] must be a non-empty string")
        cleaned.append(item.strip())
    return cleaned


def _normalize_tags(value: object) -> list[str]:
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError("new_variable_tags must be a two-element list [start_tag, end_tag]")
    start_tag, end_tag = value[0], value[1]
    valid_strings = isinstance(start_tag, str) and isinstance(end_tag, str)
    if not valid_strings or not start_tag.strip() or not end_tag.strip():
        raise ValueError("new_variable_tags entries must be non-empty strings")
    if start_tag == end_tag:
        raise ValueError("new_variable_tags start and end tags must differ")
    return [start_tag, end_tag]


def normalize_config(config: dict) -> dict:
    """Validate and normalize TextGrad orchestrator configuration."""
    if not isinstance(config, dict):
        raise ValueError("TextGrad orchestrator config must be a mapping")
    result = fields(
        config,
        dict(
            max_epochs=3,
            batch_size=3,
            steps_per_epoch=4,
            shuffle=True,
            run_validation=True,
            val_every_n_steps=1,
            backward_hops=2,
            gradient_reduction="sum",
            skip_perfect_samples=False,
            perfect_score_threshold=None,
            momentum_window=0,
            gradient_memory=0,
            constraints=[],
            in_context_examples=[],
            role_description=DEFAULT_ROLE_DESCRIPTION,
            new_variable_tags=list(DEFAULT_VARIABLE_TAGS),
            max_parse_retries=2,
            max_evidence_chars=24000,
            max_trace_chars=3000,
            seed=None,
        ),
    )

    integer(result.get("max_epochs"), "max_epochs", 1)
    integer(result.get("batch_size"), "batch_size", 1)
    steps_per_epoch = result.get("steps_per_epoch")
    if steps_per_epoch is not None:
        integer(steps_per_epoch, "steps_per_epoch", 1)
    _boolean(result.get("shuffle"), "shuffle")
    _boolean(result.get("run_validation"), "run_validation")
    integer(result.get("val_every_n_steps"), "val_every_n_steps", 1)

    backward_hops = result.get("backward_hops")
    if isinstance(backward_hops, bool) or backward_hops not in (1, 2):
        raise ValueError("backward_hops must be 1 or 2")

    reduction = result.get("gradient_reduction")
    if reduction not in GRADIENT_REDUCTIONS:
        raise ValueError(f"gradient_reduction must be one of {sorted(GRADIENT_REDUCTIONS)}")

    _boolean(result.get("skip_perfect_samples"), "skip_perfect_samples")
    threshold = result.get("perfect_score_threshold")
    if threshold is not None:
        result["perfect_score_threshold"] = number(threshold, "perfect_score_threshold")

    integer(result.get("momentum_window"), "momentum_window", 0)
    integer(result.get("gradient_memory"), "gradient_memory", 0)
    result["constraints"] = _string_list(result.get("constraints"), "constraints")
    result["in_context_examples"] = _string_list(result.get("in_context_examples"), "in_context_examples")
    text(result.get("role_description"), "role_description")
    result["new_variable_tags"] = _normalize_tags(result.get("new_variable_tags"))
    integer(result.get("max_parse_retries"), "max_parse_retries", 0)
    integer(result.get("max_evidence_chars"), "max_evidence_chars", 500)
    integer(result.get("max_trace_chars"), "max_trace_chars", 200)

    seed = result.get("seed")
    if seed is not None:
        integer(seed, "seed", 0)

    return result


def prepare(config: dict, *, operators, tasks, **requirements) -> tuple[dict, dict, bool]:
    """Validate TextGrad configuration and required splits at assembly time."""
    normalized = normalize_config(config)
    train_tasks = [task for task in tasks if getattr(task, "split", None) == "train"]
    if not train_tasks:
        raise ValueError("TextGrad requires nonempty Train tasks")
    if normalized.get("run_validation"):
        val_tasks = [task for task in tasks if getattr(task, "split", None) == "val"]
        if not val_tasks:
            raise ValueError("TextGrad with run_validation=true requires nonempty Validation tasks")
    return normalized, dict(textgrad=normalized), True
