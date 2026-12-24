# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Expand the opt-in binary reward preset before normal component validation."""

from math import isfinite

from corsi.adapters.benchmark.binding import resolve_reference
from corsi.substrate.configuration import ConfigurationError, fields


def _is_finite_num(value) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and isfinite(value)


def _section(parent, name):
    value = parent.get(name)
    if not isinstance(value, dict):
        raise ConfigurationError(name, "Expected a mapping for the reward preset")
    return value


def _resolve_native_benchmark(raw_benchmark):
    if "use" not in raw_benchmark and "config" not in raw_benchmark:
        raise ConfigurationError("evaluation.benchmark", "Declare use/variant or module, name and config")
    try:
        resolved = resolve_reference(raw_benchmark)
    except (ValueError, KeyError) as exc:
        raise ConfigurationError("evaluation.benchmark", str(exc)) from None
    return {
        "module": resolved.get("module"),
        "name": resolved.get("name"),
        "config": resolved.get("config", {}),
    }


def _sync_opt_in_target_toggle(recipe, mode: str) -> None:
    """Toggle `run_official_eval` only when declared on `target.adapter.config`.

    Standard Targets and `target.kind: agent` configs already disable official scoring in `self`
    mode at the Benchmark layer via `ConfiguredBenchmark`, so `run_official_eval` is never
    force-injected into Targets that do not declare it.
    """
    target_section = _section(recipe, "target")
    adapter = target_section.get("adapter")
    if isinstance(adapter, dict):
        target_cfg = adapter.get("config")
        if target_cfg is not None and not isinstance(target_cfg, dict):
            raise ConfigurationError("target.adapter.config", "Expected a mapping for target adapter config")
        if isinstance(target_cfg, dict) and "run_official_eval" in target_cfg:
            target_cfg["run_official_eval"] = mode != "self"
    elif target_section.get("kind") != "agent":
        raise ConfigurationError("target.adapter", "Expected a mapping for the reward preset")


def expand_reward(recipe):
    """Expand a private recipe copy. Frozen recipes contain only resolved component bindings."""
    options = fields(
        recipe.pop("reward"),
        {
            "manifest": None,
            "model": None,
            "mechanism_check_ids": None,
            "lessons_log_path": None,
            "max_official_regressions": None,
            "include_coverage_gap": True,
            "quality_weight": 0.0,
            "max_quality_regression": None,
            "native_metric": "reward",
        },
        ("mode",),
    )
    metric = options.get("native_metric")
    if not isinstance(metric, str) or not metric.strip() or metric.strip() != metric:
        raise ConfigurationError("reward.native_metric", "Expected a native binary success metric name")
    mode = options.get("mode")
    if mode not in ("official", "self", "hybrid"):
        raise ConfigurationError("reward.mode", "Expected official, self or hybrid")
    mech_ids = options.get("mechanism_check_ids")
    if mech_ids is not None and (
        not isinstance(mech_ids, list) or any(not isinstance(item, str) or not item.strip() for item in mech_ids)
    ):
        raise ConfigurationError("reward.mechanism_check_ids", "Expected a list of nonempty check ID strings")
    lessons_log = options.get("lessons_log_path")
    if lessons_log is not None and (not isinstance(lessons_log, str) or not lessons_log.strip()):
        raise ConfigurationError("reward.lessons_log_path", "Expected a nonempty path string")
    inc_gap = options.get("include_coverage_gap")
    if not isinstance(inc_gap, bool):
        raise ConfigurationError("reward.include_coverage_gap", "Expected a boolean")
    q_weight = options.get("quality_weight")
    if not _is_finite_num(q_weight) or not 0.0 <= float(q_weight) < 1.0:
        raise ConfigurationError("reward.quality_weight", "Expected a finite float in [0.0, 1.0)")
    max_q_reg = options.get("max_quality_regression")
    if max_q_reg is not None and (not _is_finite_num(max_q_reg) or float(max_q_reg) < 0.0):
        raise ConfigurationError("reward.max_quality_regression", "Expected a nonnegative float or null")
    judge_model = options.get("model")
    if judge_model is not None and not isinstance(judge_model, dict):
        raise ConfigurationError("reward.model", "Expected a mapping with name, base_url_env and api_key_env")

    evaluation = _section(recipe, "evaluation")
    raw_benchmark = _section(evaluation, "benchmark")
    resolved_native = _resolve_native_benchmark(raw_benchmark)

    manifest = options.get("manifest")
    if mode != "official" and (not isinstance(manifest, str) or not manifest.strip()):
        raise ConfigurationError("reward.manifest", "A checks manifest is required")
    _sync_opt_in_target_toggle(recipe, mode)

    operators = _section(_section(recipe, "orchestrator"), "operators")
    gate = {"mode": mode, "strict": True}
    if mode == "hybrid":
        gate["max_official_regressions"] = options.get("max_official_regressions")
        gate["quality_weight"] = float(q_weight)
        gate["max_quality_regression"] = None if max_q_reg is None else float(max_q_reg)
    operators["gate"] = {"use": "hybrid_coplay_gate", "config": gate}
    diagnose_cfg = {"mode": mode}
    if mode != "official" and mech_ids is not None:
        diagnose_cfg["mechanism_check_ids"] = list(mech_ids)
    if mode == "hybrid":
        if lessons_log is not None:
            diagnose_cfg["lessons_log_path"] = lessons_log
        diagnose_cfg["include_coverage_gap"] = inc_gap
    operators["diagnose"] = {"use": "hybrid_coplay_diagnose", "config": diagnose_cfg}
    evaluation["primary_metric"] = metric
    if mode == "self":
        config = {"manifest": manifest, "native_input": resolved_native}
        if judge_model is not None:
            config["model"] = judge_model
        evaluation.update(benchmark={"use": "configured", "config": config}, primary_metric="quality_lower_bound")
    elif mode == "hybrid":
        checks_cfg = {"manifest": manifest}
        if judge_model is not None:
            checks_cfg["model"] = judge_model
        config = {
            "native": resolved_native,
            "checks": checks_cfg,
            "native_requirements": {metric: 1.0},
            "preserve_native_input": True,
        }
        if mech_ids:
            config["mechanism_check_ids"] = list(mech_ids)
        evaluation.update(benchmark={"use": "hybrid", "config": config}, primary_metric=f"native.{metric}")
