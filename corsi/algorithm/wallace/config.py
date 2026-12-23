# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Validate Wallace RSI orchestrator settings at Recipe assembly time."""

from __future__ import annotations

import math

from corsi.substrate.configuration import ConfigurationError, fields, integer, number

from .measurement import GapRules
from .sampling import SamplingRules
from .tree import PlacementRules

_POLICIES = (("gap", GapRules), ("sampling", SamplingRules), ("placement", PlacementRules))
_DERIVED_GAP_RULE_KEYS = frozenset({"gain_gap", "pass_threshold"})


def normalize_config(config):
    """Validate and normalize Wallace RSI search hyperparameters."""
    result = fields(
        config,
        dict(
            gap={},
            sampling={},
            placement={},
            proposal_concurrency=4,
            digester_concurrency=8,
            episode_budget=0,
            stall_draw_limit=24,
            window_size=4,
            held_out_top_k=5,
            held_out_episodes=4,
            held_out_training_weight=0.25,
            search_tree_chars=6000,
            surface_history_nodes=None,
        ),
    )
    for name in (
        "proposal_concurrency",
        "digester_concurrency",
        "window_size",
        "held_out_top_k",
        "held_out_episodes",
        "search_tree_chars",
    ):
        integer(result.get(name), name, minimum=1)
    for name in ("episode_budget", "stall_draw_limit"):
        integer(result.get(name), name, minimum=0)
    weight = result.get("held_out_training_weight")
    number(weight, "held_out_training_weight", inclusive=True)
    if not (math.isfinite(weight) and 0.0 <= float(weight) <= 1.0):
        raise ConfigurationError("held_out_training_weight", "Expected a number in [0, 1]")
    history_nodes = result.get("surface_history_nodes")
    if history_nodes is not None:
        integer(history_nodes, "surface_history_nodes", minimum=1)
    for name, policy in _POLICIES:
        group = result.get(name)
        if not isinstance(group, dict):
            raise ConfigurationError(name, "Expected a mapping")
        if name == "gap":
            derived = sorted(_DERIVED_GAP_RULE_KEYS & set(group))
            if derived:
                keys = ", ".join(derived)
                raise ConfigurationError(
                    "gap",
                    f"gap no longer accepts {keys}: both are derived from strictness and task_episodes",
                )
        if name == "sampling" and "random_seed" in group:
            raise ConfigurationError(
                "sampling",
                "sampling.random_seed is controlled by loop.run_seed; remove sampling.random_seed",
            )
        try:
            policy(**group)
        except TypeError as exc:
            raise ConfigurationError(name, f"Unknown or invalid setting: {exc}") from None
        except ValueError as exc:
            raise ConfigurationError(name, str(exc)) from None
    return result


def validate_loop(config, loop):
    """Ensure scheduling quotas admit Wallace RSI's concurrent draws and window size."""
    needed = max(config.get("proposal_concurrency"), config.get("window_size"))
    if needed > 1:
        from corsi.kernel.scheduling import resolve_scheduling_config

        resolved = resolve_scheduling_config(loop.get("scheduling"))
        capacity = min(resolved.search_frontier, resolved.compute_slots)
        if capacity < needed:
            raise ValueError(
                "Wallace RSI proposal_concurrency and window_size exceed loop.scheduling capacity "
                "(search.frontier / compute.slots)"
            )


def prepare(config, *, tasks, evaluation_options=None, **requirements):
    """Validate required Train split and single-repetition evaluation protocol."""
    _ = requirements
    if not any(task.split == "train" for task in tasks):
        raise ValueError("Wallace RSI requires a nonempty Train split")
    if isinstance(evaluation_options, dict):
        repetitions = evaluation_options.get("repetitions")
        if repetitions is not None and repetitions != 1:
            raise ValueError("Wallace RSI requires evaluation.repetitions == 1")
    return normalize_config(config), {}, False
