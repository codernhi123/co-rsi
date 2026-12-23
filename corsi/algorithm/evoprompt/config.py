# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Configuration validation, loop concurrency checks, and preparation for EvoPrompt."""

from __future__ import annotations

from corsi.substrate.configuration import ConfigurationError, fields, integer

EVO_MODES = ("de", "ga")
SEL_MODES = ("wheel", "random", "tour")
GA_MODES = ("topk", "std")
DE_TEMPLATE_VERSIONS = ("v1", "v2", "v3")
DEMO_DOMAINS = ("auto", "sim", "cls", "sum", "qa")
INITIAL_MODES = ("para_topk", "para_bottomk", "para_randomk", "topk", "bottomk", "randomk")


def _boolean(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigurationError(name, "Expected a boolean")
    return value


def _validate_initial_prompts(value: object) -> list[str]:
    if not isinstance(value, list):
        raise ConfigurationError("initial_prompts", "Expected a list of strings")
    cleaned: list[str] = []
    for idx, item in enumerate(value):
        if not isinstance(item, str) or not item.strip() or "\0" in item:
            raise ConfigurationError(
                f"initial_prompts[{idx}]",
                "Expected a nonempty UTF-8 prompt string without NUL bytes",
            )
        cleaned.append(item.strip())
    return cleaned


def normalize_config(config: dict | None) -> dict:
    """Validate and normalize EvoPrompt orchestrator parameters."""
    if config is not None and not isinstance(config, dict):
        raise ConfigurationError("", "EvoPrompt orchestrator config must be a mapping")
    result = fields(
        config or {},
        dict(
            evo_mode="de",
            popsize=10,
            budget=10,
            sel_mode="wheel",
            ga_mode="topk",
            template="v1",
            donor_random=False,
            demo_domain="auto",
            initial_mode="para_topk",
            initial_prompts=[],
            seed=None,
            max_workers=1,
            max_generation_retries=2,
            max_val_candidates=3,
            deduplicate_population=True,
        ),
    )

    if result["evo_mode"] not in EVO_MODES:
        raise ConfigurationError("evo_mode", f"Expected one of {', '.join(EVO_MODES)}")
    if result["sel_mode"] not in SEL_MODES:
        raise ConfigurationError("sel_mode", f"Expected one of {', '.join(SEL_MODES)}")
    if result["ga_mode"] not in GA_MODES:
        raise ConfigurationError("ga_mode", f"Expected one of {', '.join(GA_MODES)}")
    if result["template"] not in DE_TEMPLATE_VERSIONS:
        raise ConfigurationError("template", f"Expected one of {', '.join(DE_TEMPLATE_VERSIONS)}")
    if result["demo_domain"] not in DEMO_DOMAINS:
        raise ConfigurationError("demo_domain", f"Expected one of {', '.join(DEMO_DOMAINS)}")
    if result["initial_mode"] not in INITIAL_MODES:
        raise ConfigurationError("initial_mode", f"Expected one of {', '.join(INITIAL_MODES)}")

    min_pop = 4 if result["evo_mode"] == "de" else 2
    integer(result["popsize"], "popsize", min_pop)
    integer(result["budget"], "budget", 1)
    if result["seed"] is not None:
        integer(result["seed"], "seed", 0)
    integer(result["max_workers"], "max_workers", 1)
    integer(result["max_generation_retries"], "max_generation_retries", 0)
    integer(result["max_val_candidates"], "max_val_candidates", 1)

    _boolean(result["donor_random"], "donor_random")
    _boolean(result["deduplicate_population"], "deduplicate_population")
    result["initial_prompts"] = _validate_initial_prompts(result["initial_prompts"])
    return result


def validate_loop(config: dict, loop: dict) -> None:
    """Verify loop.scheduling capacity accommodates configured EvoPrompt concurrency."""
    needed = min(config["popsize"], config["max_workers"])
    if needed > 1:
        from corsi.kernel.scheduling import resolve_scheduling_config

        resolved = resolve_scheduling_config(loop.get("scheduling"))
        available = min(resolved.search_frontier, resolved.compute_slots)
        if available < needed:
            raise ValueError(
                "EvoPrompt parallel execution requires loop.scheduling capacity "
                "(quotas.search.frontier and quotas.compute.slots) >= min(popsize, max_workers)"
            )


def prepare(config: dict, *, tasks=(), **requirements) -> tuple[dict, dict, bool]:
    """Validate orchestrator config and Train/Validation splits at assembly time."""
    normalized = normalize_config(config)
    has_train = any(getattr(task, "split", None) == "train" for task in tasks)
    has_val = any(getattr(task, "split", None) == "val" for task in tasks)
    if not has_train or not has_val:
        raise ValueError("EvoPrompt requires nonempty Train and Validation splits")
    return normalized, dict(search=normalized), False
