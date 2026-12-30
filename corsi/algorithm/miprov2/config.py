# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Configuration schema and auto-preset resolution for MIPROv2."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from corsi.substrate.configuration import ConfigurationError, fields, integer, number

PLAN = "miprov2.plan.v1"

# Official DSPy MIPROv2 AUTO_RUN_SETTINGS reference table
# (dspy/teleprompt/mipro_optimizer_v2.py).
AUTO_RUN_SETTINGS: dict[str, dict[str, int]] = {
    "light": {"n": 6, "val_size": 100},
    "medium": {"n": 12, "val_size": 300},
    "heavy": {"n": 18, "val_size": 1000},
}

BOOTSTRAPPED_FEWSHOT_EXAMPLES_IN_CONTEXT = 3
DEFAULT_DEMO_HEADER = "## Examples"
DEFAULT_DEMO_START_MARKER = "<!-- MIPRO_DEMOS_START -->"
DEFAULT_DEMO_END_MARKER = "<!-- MIPRO_DEMOS_END -->"

DEFAULTS: dict[str, Any] = {
    "auto": None,
    "max_bootstrapped_demos": 4,
    "max_labeled_demos": 4,
    "num_candidates": 6,
    "num_instruct_candidates": None,
    "num_fewshot_candidates": None,
    "num_trials": None,
    "minibatch": True,
    "minibatch_size": 35,
    "minibatch_full_eval_steps": 5,
    "bootstrap_pool_size": None,
    "metric_threshold": None,
    "data_aware_proposer": True,
    "program_aware_proposer": True,
    "fewshot_aware_proposer": True,
    "tip_aware_proposer": True,
    "view_data_batch_size": 10,
    "max_summary_batches": 10,
    "n_startup_trials": 10,
    "tpe_gamma": 0.25,
    "tpe_prior_weight": 1.0,
    "tpe_multivariate": True,
    "max_demo_chars": 2000,
    "max_evidence_chars": 24000,
    "demo_section_header": DEFAULT_DEMO_HEADER,
    "seed": None,
}

_REQUIRED_SLOTS = ("diagnose", "optimize", "filter")


def _boolean(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigurationError(name, "Expected a boolean")
    return value


def _optional_int(value: Any, name: str, *, minimum: int) -> int | None:
    if value is None:
        return None
    return integer(value, name, minimum=minimum)


def _optional_float(value: Any, name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ConfigurationError(name, "Expected a finite number")
    return float(value)


def _validate_auto(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value not in AUTO_RUN_SETTINGS:
        allowed = ", ".join(sorted(AUTO_RUN_SETTINGS))
        raise ConfigurationError("auto", f"Expected null or one of: {allowed}")
    return value


def _validate_demo_header(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError("demo_section_header", "Expected a nonempty string")
    return value.strip()


def normalize_config(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate and normalize MIPROv2 orchestrator configuration."""
    cfg = fields(raw or {}, DEFAULTS)
    cfg["auto"] = _validate_auto(cfg.get("auto"))
    cfg["max_bootstrapped_demos"] = integer(cfg.get("max_bootstrapped_demos"), "max_bootstrapped_demos", minimum=0)
    cfg["max_labeled_demos"] = integer(cfg.get("max_labeled_demos"), "max_labeled_demos", minimum=0)
    cfg["num_candidates"] = _optional_int(cfg.get("num_candidates"), "num_candidates", minimum=2)
    cfg["num_instruct_candidates"] = _optional_int(
        cfg.get("num_instruct_candidates"), "num_instruct_candidates", minimum=1
    )
    cfg["num_fewshot_candidates"] = _optional_int(
        cfg.get("num_fewshot_candidates"), "num_fewshot_candidates", minimum=1
    )
    cfg["num_trials"] = _optional_int(cfg.get("num_trials"), "num_trials", minimum=1)
    cfg["minibatch"] = _boolean(cfg.get("minibatch"), "minibatch")
    cfg["minibatch_size"] = integer(cfg.get("minibatch_size"), "minibatch_size", minimum=1)
    cfg["minibatch_full_eval_steps"] = integer(
        cfg.get("minibatch_full_eval_steps"), "minibatch_full_eval_steps", minimum=1
    )
    cfg["bootstrap_pool_size"] = _optional_int(cfg.get("bootstrap_pool_size"), "bootstrap_pool_size", minimum=1)
    cfg["metric_threshold"] = _optional_float(cfg.get("metric_threshold"), "metric_threshold")
    cfg["data_aware_proposer"] = _boolean(cfg.get("data_aware_proposer"), "data_aware_proposer")
    cfg["program_aware_proposer"] = _boolean(cfg.get("program_aware_proposer"), "program_aware_proposer")
    cfg["fewshot_aware_proposer"] = _boolean(cfg.get("fewshot_aware_proposer"), "fewshot_aware_proposer")
    cfg["tip_aware_proposer"] = _boolean(cfg.get("tip_aware_proposer"), "tip_aware_proposer")
    cfg["view_data_batch_size"] = integer(cfg.get("view_data_batch_size"), "view_data_batch_size", minimum=1)
    cfg["max_summary_batches"] = integer(cfg.get("max_summary_batches"), "max_summary_batches", minimum=1)
    cfg["n_startup_trials"] = integer(cfg.get("n_startup_trials"), "n_startup_trials", minimum=0)
    cfg["tpe_gamma"] = number(cfg.get("tpe_gamma"), "tpe_gamma", minimum=0.0, inclusive=False)
    if cfg["tpe_gamma"] >= 1.0:
        raise ConfigurationError("tpe_gamma", "Must be strictly less than 1.0")
    cfg["tpe_prior_weight"] = number(cfg.get("tpe_prior_weight"), "tpe_prior_weight", minimum=0.0, inclusive=False)
    cfg["tpe_multivariate"] = _boolean(cfg.get("tpe_multivariate"), "tpe_multivariate")
    cfg["max_demo_chars"] = integer(cfg.get("max_demo_chars"), "max_demo_chars", minimum=128)
    cfg["max_evidence_chars"] = integer(cfg.get("max_evidence_chars"), "max_evidence_chars", minimum=512)
    cfg["demo_section_header"] = _validate_demo_header(cfg.get("demo_section_header"))
    cfg["seed"] = _optional_int(cfg.get("seed"), "seed", minimum=0)
    return cfg


def is_zeroshot(config: Mapping[str, Any]) -> bool:
    """Return True when both bootstrapped and labeled demo limits are zero."""
    return int(config.get("max_bootstrapped_demos", 0)) == 0 and int(config.get("max_labeled_demos", 0)) == 0


def resolve_search_dimensions(config: Mapping[str, Any], *, num_files: int = 1) -> dict[str, int]:
    """Resolve effective candidate counts and TPE trial count matching DSPy MIPROv2."""
    zeroshot = is_zeroshot(config)
    auto_key = config.get("auto")
    if isinstance(auto_key, str) and auto_key in AUTO_RUN_SETTINGS:
        base_n = AUTO_RUN_SETTINGS[auto_key]["n"]
    else:
        raw_n = config.get("num_candidates")
        base_n = int(raw_n) if raw_n is not None else 6

    raw_inst = config.get("num_instruct_candidates")
    if raw_inst is not None:
        num_instruct = int(raw_inst)
    elif zeroshot:
        num_instruct = base_n
    else:
        num_instruct = max(2, int(base_n * 0.5))

    raw_fewshot = config.get("num_fewshot_candidates")
    if zeroshot:
        num_fewshot = 1
    elif raw_fewshot is not None:
        num_fewshot = int(raw_fewshot)
    else:
        num_fewshot = base_n

    num_vars = max(1, num_files) * (1 if zeroshot else 2)
    raw_trials = config.get("num_trials")
    if raw_trials is not None:
        num_trials = int(raw_trials)
    else:
        num_trials = int(max(2.0 * num_vars * math.log2(max(2, base_n)), 1.5 * base_n))

    return {
        "base_n": base_n,
        "num_instruct_candidates": max(1, num_instruct),
        "num_fewshot_candidates": max(1, num_fewshot),
        "num_trials": max(1, num_trials),
    }


def prepare(config: Mapping[str, Any] | None, *, operators: Mapping[str, Any], tasks: Any, **requirements: Any):
    """Validate orchestrator config, required stages, and Train/Val task splits."""
    normalized = normalize_config(config)
    missing = [stage for stage in _REQUIRED_SLOTS if stage not in operators]
    if missing:
        raise ValueError(f"MIPROv2 orchestrator requires operator stage(s): {', '.join(missing)}")

    train_tasks = [t for t in tasks if getattr(t, "split", None) == "train"]
    val_tasks = [t for t in tasks if getattr(t, "split", None) == "val"]
    if not train_tasks:
        raise ValueError("MIPROv2 requires a nonempty Train split for demo bootstrapping and dataset summary")
    if not val_tasks:
        raise ValueError("MIPROv2 requires a nonempty Validation split for baseline and candidate selection")

    identity = dict(normalized)
    identity.pop("seed", None)
    return normalized, {"miprov2": identity}, True
