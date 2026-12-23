# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Configuration validation and assembly checks for DarwinX."""

from __future__ import annotations

from corsi.substrate.configuration import fields, integer

PARENT_STRATEGIES = frozenset(("mixed_high_score", "llm_first"))

DEFAULT_SKILL_PATH_MARKERS = ("skills/", "skill.md", "bundled-skills")
DEFAULT_SHARED_CORE_PATHS = ("runtime/", "tools/", "src/")


def _boolean(value, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")
    return value


def _bounded_float(
    value,
    name: str,
    *,
    low: float = 0.0,
    high: float | None = None,
    strictly_positive: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    numeric = float(value)
    if strictly_positive and numeric <= low:
        raise ValueError(f"{name} must be > {low}")
    if not strictly_positive and numeric < low:
        raise ValueError(f"{name} must be >= {low}")
    if high is not None and numeric > high:
        raise ValueError(f"{name} must be <= {high}")
    return numeric


def _string_list(value, name: str) -> list[str]:
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{name} must be a list of non-empty strings")
    items: list[str] = []
    for entry in value:
        if not isinstance(entry, str) or not entry.strip():
            raise ValueError(f"{name} entries must be non-empty strings")
        items.append(entry.strip().lower())
    return items


def _clusters_map(value) -> dict[str, list[str]]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("clusters must be a mapping of cluster name to substring list")
    normalized: dict[str, list[str]] = {}
    for key, substrings in value.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("clusters keys must be non-empty strings")
        normalized[key.strip()] = _string_list(substrings, f"clusters[{key!r}]")
    return normalized


def normalize_config(config: dict) -> dict:
    """Validate and normalize DarwinX orchestrator configuration."""
    if not isinstance(config, dict):
        raise ValueError("DarwinX orchestrator config must be a mapping")
    result = fields(
        config,
        dict(
            total_steps=6,
            max_loop_iters=2,
            max_workers=1,
            n_failure_tasks=2,
            guard_enabled=True,
            guard_count=2,
            guard_strict=False,
            mini_eval_k_samples=1,
            confirm_before_parent=True,
            confirm_k_samples=1,
            defer_node_full_eval=False,
            fixed_eval_panel=False,
            eval_panel_size=0,
            preserve_extend=True,
            require_extension=True,
            regression_tolerance=0.0,
            regression_margin=0.05,
            pass_threshold=1.0,
            reasoned_verdict=True,
            specialist_contract=False,
            fragility_cutoff=0.35,
            routed_code=False,
            anti_cheat=True,
            overfit_guard=True,
            additive_scope=True,
            max_deletions=40,
            shared_core_churn_budget=40,
            new_core_file_churn_budget=250,
            skill_path_markers=list(DEFAULT_SKILL_PATH_MARKERS),
            shared_core_paths=list(DEFAULT_SHARED_CORE_PATHS),
            prune_enabled=False,
            prune_rate=0.2,
            prune_min_lineage=3,
            consolidate_enabled=False,
            consolidate_rate=0.3,
            consolidate_rate_late=0.5,
            consolidate_late_depth=5,
            consolidate_min_lineage=2,
            consolidate_force_k=0,
            consolidate_on_bloat=False,
            parent_strategy="mixed_high_score",
            broaden_prob=0.5,
            parent_deepest_p=0.0,
            qd_archive=True,
            qd_solved_threshold=0.0,
            archive_all=False,
            archive_max_regressions=25,
            merge_every=3,
            merge_max_parents=2,
            cluster_claim=False,
            clusters={},
            collective_knowledge=True,
            failure_theme=True,
            self_contrast=True,
            ltm_max_entries=30,
            max_val_candidates=5,
            proposer_max_attempts=3,
            seed=None,
            max_evidence_chars=24000,
            max_traces_per_candidate=12,
            max_trace_chars=3000,
        ),
    )

    for key in (
        "total_steps",
        "max_loop_iters",
        "max_workers",
        "n_failure_tasks",
        "mini_eval_k_samples",
        "confirm_k_samples",
        "prune_min_lineage",
        "ltm_max_entries",
        "max_val_candidates",
        "proposer_max_attempts",
        "max_traces_per_candidate",
    ):
        integer(result[key], key, 1)

    for key in (
        "guard_count",
        "eval_panel_size",
        "max_deletions",
        "shared_core_churn_budget",
        "new_core_file_churn_budget",
        "consolidate_min_lineage",
        "consolidate_force_k",
        "archive_max_regressions",
        "merge_every",
    ):
        integer(result[key], key, 0)
    if result["seed"] is not None:
        integer(result["seed"], "seed", 0)

    integer(result["consolidate_late_depth"], "consolidate_late_depth", 1)
    integer(result["merge_max_parents"], "merge_max_parents", 2)
    integer(result["max_evidence_chars"], "max_evidence_chars", 500)
    integer(result["max_trace_chars"], "max_trace_chars", 200)

    for flag in (
        "guard_enabled",
        "guard_strict",
        "confirm_before_parent",
        "defer_node_full_eval",
        "fixed_eval_panel",
        "preserve_extend",
        "require_extension",
        "reasoned_verdict",
        "specialist_contract",
        "routed_code",
        "anti_cheat",
        "overfit_guard",
        "additive_scope",
        "prune_enabled",
        "consolidate_enabled",
        "consolidate_on_bloat",
        "qd_archive",
        "archive_all",
        "cluster_claim",
        "collective_knowledge",
        "failure_theme",
        "self_contrast",
    ):
        _boolean(result[flag], flag)

    result["regression_tolerance"] = _bounded_float(result["regression_tolerance"], "regression_tolerance", low=0.0)
    result["regression_margin"] = _bounded_float(result["regression_margin"], "regression_margin", low=0.0, high=1.0)
    result["pass_threshold"] = _bounded_float(
        result["pass_threshold"], "pass_threshold", low=0.0, high=1.0, strictly_positive=True
    )
    result["fragility_cutoff"] = _bounded_float(result["fragility_cutoff"], "fragility_cutoff", low=0.0, high=1.0)
    result["prune_rate"] = _bounded_float(result["prune_rate"], "prune_rate", low=0.0, high=1.0)
    result["consolidate_rate"] = _bounded_float(result["consolidate_rate"], "consolidate_rate", low=0.0, high=1.0)
    result["consolidate_rate_late"] = _bounded_float(
        result["consolidate_rate_late"], "consolidate_rate_late", low=0.0, high=1.0
    )
    result["broaden_prob"] = _bounded_float(result["broaden_prob"], "broaden_prob", low=0.0, high=1.0)
    result["parent_deepest_p"] = _bounded_float(result["parent_deepest_p"], "parent_deepest_p", low=0.0, high=1.0)
    result["qd_solved_threshold"] = _bounded_float(
        result["qd_solved_threshold"], "qd_solved_threshold", low=0.0, high=1.0
    )

    if result["parent_strategy"] not in PARENT_STRATEGIES:
        raise ValueError(f"parent_strategy must be one of {sorted(PARENT_STRATEGIES)}")

    result["skill_path_markers"] = _string_list(result["skill_path_markers"], "skill_path_markers")
    result["shared_core_paths"] = _string_list(result["shared_core_paths"], "shared_core_paths")
    result["clusters"] = _clusters_map(result["clusters"])

    # Coupled-parameter invariants aligned with Beagle DarwinXConfig.
    if result["defer_node_full_eval"] and not result["fixed_eval_panel"]:
        raise ValueError(
            "defer_node_full_eval requires fixed_eval_panel=True so node scores share a consistent denominator"
        )
    if result["merge_every"] > 0 and result["total_steps"] <= result["merge_every"]:
        raise ValueError(
            f"merge_every={result['merge_every']} requires total_steps > {result['merge_every']} "
            f"(got total_steps={result['total_steps']})"
        )
    if result["consolidate_force_k"] > 0 and not result["consolidate_enabled"]:
        raise ValueError("consolidate_force_k > 0 requires consolidate_enabled=True")
    if result["consolidate_on_bloat"] and not result["consolidate_enabled"]:
        raise ValueError("consolidate_on_bloat requires consolidate_enabled=True")
    if result["prune_enabled"] or result["consolidate_enabled"]:
        p_prune = result["prune_rate"] if result["prune_enabled"] else 0.0
        p_cons = result["consolidate_rate_late"] if result["consolidate_enabled"] else 0.0
        additive_share = (1.0 - p_prune) * (1.0 - p_cons)
        if additive_share + 1e-9 < 0.10:
            raise ValueError(
                f"prune_rate={p_prune} with consolidate_rate_late={p_cons} leaves only "
                f"{additive_share:.1%} additive nodes (must be >= 10%)"
            )

    return result


def validate_loop(config: dict, loop: dict) -> None:
    """Ensure loop.scheduling accommodates DarwinX's configured parallel branch workers."""
    needed = config["max_workers"]
    if needed > 1:
        from corsi.kernel.scheduling import resolve_scheduling_config

        resolved = resolve_scheduling_config(loop.get("scheduling"))
        capacity = min(resolved.search_frontier, resolved.compute_slots)
        if capacity < needed:
            raise ValueError(
                "DarwinX max_workers exceeds loop.scheduling capacity "
                "(search.frontier / compute.slots)"
            )


def prepare(config: dict, *, operators, tasks, **requirements) -> tuple[dict, dict, bool]:
    """Validate DarwinX configuration and required Train/Validation splits at assembly time."""
    config = normalize_config(config)
    train_tasks = [task for task in tasks if getattr(task, "split", None) == "train"]
    val_tasks = [task for task in tasks if getattr(task, "split", None) == "val"]
    if not train_tasks:
        raise ValueError("DarwinX requires non-empty train tasks")
    if not val_tasks:
        raise ValueError("DarwinX requires non-empty val tasks")
    if config["eval_panel_size"] > len(train_tasks):
        raise ValueError("eval_panel_size cannot exceed the number of train tasks")
    return config, dict(search=config), True
