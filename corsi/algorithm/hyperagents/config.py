# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""HyperAgents (DGM-H) configuration validation and staged Train task splits."""

from corsi.substrate.configuration import ConfigurationError, fields, integer, number

PARENT_SELECTION_METHODS = ("random", "latest", "best", "score_prop", "score_child_prop")
PARENT_SCORE_SPLITS = ("val", "train")
CHILD_PENALTY_MODES = ("exp_cubic", "inverse")
BASELINE_MODES = (None, "no_selfimprove", "no_archive")
OPTIMIZE_OPTIONS = ("only_agent", "ensemble", "both")


def _normalize_meta_paths(value):
    if isinstance(value, str):
        items = [value]
    elif isinstance(value, (list, tuple)):
        items = list(value)
    else:
        raise ConfigurationError("meta_agent_paths", "Expected a string or list of relative file paths")
    normalized = []
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise ConfigurationError("meta_agent_paths", "Each meta agent path must be a nonempty string")
        cleaned = item.strip().lstrip("./")
        if cleaned not in normalized:
            normalized.append(cleaned)
    if not normalized:
        raise ConfigurationError("meta_agent_paths", "Must contain at least one meta agent path")
    return tuple(normalized)


def normalize_config(config):
    result = fields(
        config,
        dict(
            parent_selection="score_child_prop",
            parent_score_split="val",
            child_penalty_mode="exp_cubic",
            top_k_midpoint=3,
            sigmoid_scale=10.0,
            skip_staged_eval=False,
            staged_eval_samples=10,
            staged_eval_threshold=0.0,
            staged_eval_strict_gt=True,
            run_baseline=None,
            meta_agent_paths=("prompts/meta_agent.md",),
            reset_task_agent=False,
            reset_meta_agent=False,
            diagnose_max_attempts=3,
            seed=None,
            max_evidence_chars=30000,
            max_archive_entries_in_context=20,
            max_val_candidates=5,
            edit_select_parent=False,
            select_parent_entrypoint="select_next_parent.py",
            sandbox_hook_timeout=10.0,
            optimize_option="only_agent",
            ensemble_entrypoint="ensemble.py",
            ensemble_max_members=5,
        ),
    )
    for key in (
        "top_k_midpoint",
        "staged_eval_samples",
        "diagnose_max_attempts",
        "max_evidence_chars",
        "max_archive_entries_in_context",
        "max_val_candidates",
        "ensemble_max_members",
    ):
        integer(result[key], key, 1)
    if result["seed"] is not None:
        integer(result["seed"], "seed")
    else:
        result.pop("seed", None)
    if result["parent_selection"] not in PARENT_SELECTION_METHODS:
        raise ConfigurationError(
            "parent_selection", f"Expected one of {', '.join(PARENT_SELECTION_METHODS)}"
        )
    if result["parent_score_split"] not in PARENT_SCORE_SPLITS:
        raise ConfigurationError(
            "parent_score_split", f"Expected one of {', '.join(PARENT_SCORE_SPLITS)}"
        )
    if result["child_penalty_mode"] not in CHILD_PENALTY_MODES:
        raise ConfigurationError(
            "child_penalty_mode", f"Expected one of {', '.join(CHILD_PENALTY_MODES)}"
        )
    if result["run_baseline"] not in BASELINE_MODES:
        allowed = ", ".join(str(mode) for mode in BASELINE_MODES)
        raise ConfigurationError("run_baseline", f"Expected one of {allowed}")
    if result["optimize_option"] not in OPTIMIZE_OPTIONS:
        raise ConfigurationError("optimize_option", f"Expected one of {', '.join(OPTIMIZE_OPTIONS)}")
    for key in ("select_parent_entrypoint", "ensemble_entrypoint"):
        if not isinstance(result[key], str) or not result[key].strip():
            raise ConfigurationError(key, "Expected a nonempty relative path")
        result[key] = result[key].strip().lstrip("./")
    number(result["sigmoid_scale"], "sigmoid_scale", 0.0, inclusive=False)
    number(result["staged_eval_threshold"], "staged_eval_threshold", 0.0, inclusive=True)
    number(result["sandbox_hook_timeout"], "sandbox_hook_timeout", 0.0, inclusive=False)
    for key in (
        "skip_staged_eval",
        "staged_eval_strict_gt",
        "reset_task_agent",
        "reset_meta_agent",
        "edit_select_parent",
    ):
        if not isinstance(result[key], bool):
            raise ConfigurationError(key, "Expected a boolean")
    result["meta_agent_paths"] = list(_normalize_meta_paths(result["meta_agent_paths"]))
    return result


def staged_task_subsets(task_ids, config):
    """Partition frozen Train task IDs into staged (small) and full-extra tiers."""
    ordered = list(task_ids)
    if config["skip_staged_eval"] or config["staged_eval_samples"] >= len(ordered):
        return tuple(ordered), (), 1.0
    staged_end = min(len(ordered), config["staged_eval_samples"])
    staged = tuple(ordered[:staged_end])
    full_extra = tuple(ordered[staged_end:])
    frac = len(staged) / len(ordered) if ordered else 1.0
    return staged, full_extra, frac


def prepare(config, *, tasks, **requirements):
    if not all(any(task.split == split for task in tasks) for split in ("train", "val")):
        raise ValueError("HyperAgents requires nonempty Train and Validation splits")
    return normalize_config(config), {}, False
