# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Configuration validation, concurrency checks, and assembly preparation for Harness^2."""

from __future__ import annotations

from typing import Any

from corsi.substrate.configuration import fields, integer

_RECURSION_MODES = frozenset({"parallel", "sequential"})
_RECURSION_ALIASES = {
    "parallel": "parallel",
    "agg": "parallel",
    "sequential": "sequential",
    "seq": "sequential",
}
_DELIVERY_MODES = frozenset({"offline", "online"})

DEFAULTS: dict[str, Any] = {
    "recursion_mode": "parallel",
    "k": 1,
    "mode": "offline",
    "max_tasks": 4,
    "per_domain_max_tasks": False,
    "stage_attempts": 2,
    "propose_workers": 1,
    "rollout_workers": 1,
    "enable_library": True,
    "enable_scoping": True,
    "enable_composition": True,
    "consolidate_library": True,
    "eval_every": 1,
    "shuffle": True,
    "domain_field": None,
    "always_on_max_chars": 24000,
    "autotrigger_skills": True,
    "verify_python_syntax": True,
    "verify_json_and_hooks": True,
    "verify_skill_frontmatter": True,
    "verify_script_refs": True,
    "forbid_grader_verdicts": True,
    "forbid_template_braces": False,
    "max_library_entries_in_prompt": 5,
    "max_evidence_chars": 24000,
    "max_trace_chars": 4000,
    "max_deliverable_chars": 4000,
    "max_diff_chars": 4000,
    "work_description": "",
    "domain_word": "domain",
    "deliverable_word": "deliverable",
    "primary_metric": None,
    "seed": None,
}


_FORBIDDEN_WORK_WORDS: tuple[str, ...] = ("benchmark", "evaluation", "grader", "rubric", "score")


def _check_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")
    return value


def _check_nonempty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a nonempty string")
    return value.strip()


def normalize_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Validate and normalize Harness^2 orchestrator configuration."""
    if raw is not None and not isinstance(raw, dict):
        raise ValueError("Harness2 orchestrator config must be a mapping")
    cfg = fields({} if raw is None else raw, DEFAULTS)

    raw_rec = cfg.get("recursion_mode")
    if not isinstance(raw_rec, str) or raw_rec.strip().lower() not in _RECURSION_ALIASES:
        raise ValueError(f"recursion_mode must be one of {sorted(_RECURSION_MODES)} (or aliases 'agg'/'seq')")
    cfg["recursion_mode"] = _RECURSION_ALIASES.get(raw_rec.strip().lower(), "parallel")

    mode = cfg.get("mode")
    if not isinstance(mode, str) or mode not in _DELIVERY_MODES:
        raise ValueError(f"mode must be one of {sorted(_DELIVERY_MODES)}")

    for key, low in (
        ("k", 1),
        ("max_tasks", 1),
        ("stage_attempts", 1),
        ("propose_workers", 1),
        ("rollout_workers", 1),
        ("eval_every", 0),
        ("always_on_max_chars", 500),
        ("max_library_entries_in_prompt", 1),
        ("max_evidence_chars", 1000),
        ("max_trace_chars", 200),
        ("max_deliverable_chars", 200),
        ("max_diff_chars", 200),
    ):
        integer(cfg.get(key), key, low)

    if cfg.get("seed") is not None:
        integer(cfg.get("seed"), "seed", 0)

    for flag in (
        "per_domain_max_tasks",
        "enable_library",
        "enable_scoping",
        "enable_composition",
        "consolidate_library",
        "shuffle",
        "autotrigger_skills",
        "verify_python_syntax",
        "verify_json_and_hooks",
        "verify_skill_frontmatter",
        "verify_script_refs",
        "forbid_grader_verdicts",
        "forbid_template_braces",
    ):
        _check_bool(cfg.get(flag), flag)

    domain_field = cfg.get("domain_field")
    if domain_field is not None:
        cfg["domain_field"] = _check_nonempty_str(domain_field, "domain_field")

    work_desc = cfg.get("work_description")
    if not isinstance(work_desc, str):
        raise ValueError("work_description must be a string")
    cfg["work_description"] = work_desc.strip()
    cfg["domain_word"] = _check_nonempty_str(cfg.get("domain_word"), "domain_word")
    cfg["deliverable_word"] = _check_nonempty_str(cfg.get("deliverable_word"), "deliverable_word")
    if cfg.get("forbid_grader_verdicts", True):
        for field_name in ("work_description", "domain_word", "deliverable_word"):
            low = str(cfg.get(field_name) or "").lower()
            for bad in _FORBIDDEN_WORK_WORDS:
                if bad in low:
                    raise ValueError(
                        f"{field_name} must describe the work rather than its measurement "
                        f"(found forbidden word {bad!r})"
                    )

    primary_metric = cfg.get("primary_metric")
    if primary_metric is not None:
        cfg["primary_metric"] = _check_nonempty_str(primary_metric, "primary_metric")

    return cfg


def validate_loop(config: dict[str, Any], loop: dict[str, Any]) -> None:
    """Verify loop.scheduling quotas cover Harness^2 parallel worker settings."""
    normalized = normalize_config(config)
    needed = max(int(normalized.get("propose_workers", 1)), int(normalized.get("rollout_workers", 1)))
    if needed > 1:
        from corsi.kernel.scheduling import resolve_scheduling_config

        resolved = resolve_scheduling_config(loop.get("scheduling"))
        capacity = min(resolved.search_frontier, resolved.compute_slots)
        if capacity < needed:
            raise ValueError(
                "Harness2 propose_workers/rollout_workers exceeds loop.scheduling capacity "
                "(search.frontier / compute.slots)"
            )


def prepare(
    config: dict[str, Any],
    *,
    operators: Any,
    tasks: Any,
    **requirements: Any,
) -> tuple[dict[str, Any], dict[str, Any], bool]:
    """Validate Harness^2 configuration and required dataset splits at assembly time."""
    del operators, requirements
    normalized = normalize_config(config)
    train_tasks = [t for t in tasks if getattr(t, "split", None) == "train"]
    val_tasks = [t for t in tasks if getattr(t, "split", None) == "val"]
    if not train_tasks:
        raise ValueError("Harness2 requires at least one Train task")
    if normalized.get("mode") == "offline" and not val_tasks:
        raise ValueError("Offline Harness2 requires at least one Validation task")
    return normalized, {"search": normalized}, True
