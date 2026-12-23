# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Compose canonical fixture configurations for tests without legacy v1/v2 loaders."""

from copy import deepcopy
from pathlib import Path

import yaml

PROJECT = Path(__file__).resolve().parents[3]
ROOT = PROJECT / "tests/fixtures/experiment-composition"

_STRATEGY_TO_USE = {
    "component_rca": "default",
    "bounded_patch": "default",
    "gepa": "population",
    "ace": "ace",
    "ahe": "ahe",
    "opro": "opro",
}


def _deep_merge(base, override):
    if not isinstance(base, dict) or not isinstance(override, dict):
        return deepcopy(override)
    result = deepcopy(base)
    for key, value in override.items():
        result[key] = _deep_merge(result[key], value) if key in result else deepcopy(value)
    return result


def _read_yaml(path):
    return yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}


def _resolve_relative_dataset(benchmark, dataset_dir):
    out = deepcopy(benchmark)
    splits = (out.get("config") or {}).get("splits")
    if isinstance(splits, dict):
        out["config"]["splits"] = {
            split: str((dataset_dir / rel).resolve()) for split, rel in splits.items()
        }
    return out


def _canonicalize_override(overrides):
    """Accept canonical overrides or compact shorthand in test callers."""
    raw = deepcopy(overrides or {})
    if not isinstance(raw, dict) or not raw:
        return {}
    canonical_only = {"target", "worker", "scope", "evaluation", "broker"} & set(raw)
    if canonical_only and not ({"agent", "benchmark", "evolution", "system_prompt"} & set(raw)):
        return raw
    out = {}
    for key in ("name", "loop", "orchestrator", "trace_reference", "audit_initial_version"):
        if key in raw:
            out[key] = raw[key]
    target = deepcopy(raw.get("target") or {})
    if "agent" in raw:
        agent = deepcopy(raw["agent"])
        if "worker" in agent:
            out["worker"] = _deep_merge(out.get("worker") or {}, agent.pop("worker"))
        if "target" in agent:
            target["runtime"] = _deep_merge(target.get("runtime") or {}, agent.pop("target"))
        for field in ("backend", "environment", "resources", "components", "components_file"):
            if field in agent:
                target[field] = agent[field]
    if "system_prompt" in raw:
        target["system_prompt"] = raw["system_prompt"]
    if target:
        out["target"] = target
    evaluation = deepcopy(raw.get("evaluation") or {})
    if "benchmark" in raw:
        evaluation["benchmark"] = _deep_merge(evaluation.get("benchmark") or {}, raw["benchmark"])
    if evaluation:
        out["evaluation"] = evaluation
    if "training" in raw and isinstance(raw["training"], dict):
        rollout = {
            "module": "corsi.orchestration.operator.rollout.epoch_batch",
            "name": "EpochBatchSampler",
            "config": deepcopy(raw["training"]),
        }
        out.setdefault("orchestrator", {}).setdefault("operators", {})["rollout"] = rollout
    if "evolution" in raw and isinstance(raw["evolution"], dict):
        evo = raw["evolution"]
        scope = {}
        if "editable" in evo or "editable_components" in evo:
            scope["editable"] = evo.get("editable", evo.get("editable_components"))
        if "readonly" in evo or "readonly_components" in evo:
            scope["readonly"] = evo.get("readonly", evo.get("readonly_components"))
        if "no_access" in evo:
            scope["no_access"] = evo["no_access"]
        if "modules" in evo:
            scope["modules"] = evo["modules"]
        if scope:
            out["scope"] = scope
        orch_cfg = {}
        for field in ("edit_budget", "max_evidence_chars", "objective"):
            if field in evo:
                orch_cfg[field] = evo[field]
        if orch_cfg:
            out.setdefault("orchestrator", {}).setdefault("config", {}).update(orch_cfg)
        if "strategy" in evo and evo["strategy"] in _STRATEGY_TO_USE:
            out.setdefault("orchestrator", {})["use"] = _STRATEGY_TO_USE[evo["strategy"]]
    return out


def _apply_mode_and_policy(result, method_doc, method_id, mode, descriptor):
    from corsi.orchestration.assembly import load, operator_slots

    evo = method_doc.get("evolution") or {}
    strategy = evo.get("strategy", "component_rca")
    flow_cfg = deepcopy((method_doc.get("orchestrator") or {}).get("config") or {})
    flow_ops = deepcopy((method_doc.get("orchestrator") or {}).get("operators") or {})
    training = method_doc.get("training")

    overrides = _canonicalize_override(descriptor.get("overrides"))
    if overrides:
        result = _deep_merge(result, overrides)

    eval_only = mode == "baseline"
    if eval_only:
        result["loop"]["max_attempts"] = 0
        result["orchestrator"] = {"use": "evaluation", "config": {}, "operators": {}}
        result.pop("scope", None)
        return result

    use = (overrides.get("orchestrator") or {}).get("use") or _STRATEGY_TO_USE.get(strategy, "default")
    entry_mod = load(use)
    if getattr(entry_mod, "RETIRES_ORCHESTRATOR_SEED", False) and "seed" in flow_cfg:
        result["loop"].setdefault("run_seed", flow_cfg.pop("seed"))
    if use == "default":
        for field in ("edit_budget", "max_evidence_chars", "objective"):
            if field in evo and evo[field] is not None:
                flow_cfg.setdefault(field, evo[field])
        if strategy == "bounded_patch":
            flow_ops.setdefault("diagnose", {"use": "raw_passthrough"})
            flow_ops.setdefault(
                "optimize",
                {"module": "corsi.orchestration.operator.optimize.resource_evolution", "name": "BoundedPatchOptimize"},
            )
    elif use == "ahe":
        flow_cfg.pop("edit_budget", None)
        flow_ops.setdefault("optimize", {"use": "ahe_liteagent_mutator"})

    from corsi.application.native_methods import FLOW_STRATEGIES, METHODS, method_recipe

    effective_method = FLOW_STRATEGIES.get(use, strategy)
    if use == "default":
        base_ops = deepcopy(result.get("orchestrator", {}).get("operators") or {})
    elif effective_method in METHODS:
        base_ops = deepcopy(method_recipe(effective_method)["orchestrator"].get("operators") or {})
    else:
        base_ops = {}
    merged_ops = dict(base_ops)
    for stage, binding in flow_ops.items():
        merged_ops[stage] = (
            _deep_merge(merged_ops[stage], binding)
            if stage in merged_ops and not (binding.keys() & {"use", "module", "name"})
            else deepcopy(binding)
        )
    override_ops = (overrides.get("orchestrator") or {}).get("operators") or {}
    for stage, binding in override_ops.items():
        if stage in merged_ops and not (binding.keys() & {"use", "module", "name"}):
            merged_ops[stage] = _deep_merge(merged_ops[stage], binding)
        else:
            merged_ops[stage] = deepcopy(binding)
    if isinstance(training, dict) and training and "rollout" not in override_ops:
        if "rollout" not in merged_ops or use == "default":
            merged_ops["rollout"] = {
                "module": "corsi.orchestration.operator.rollout.epoch_batch",
                "name": "EpochBatchSampler",
                "config": deepcopy(training),
            }
    override_ops = (overrides.get("orchestrator") or {}).get("operators") or {}
    allowed_stages, fixed_stages = operator_slots(use)
    filtered_ops = {
        stage: binding
        for stage, binding in merged_ops.items()
        if (stage in allowed_stages and stage not in fixed_stages) or stage in override_ops
    }
    merged_cfg = _deep_merge(flow_cfg, (overrides.get("orchestrator") or {}).get("config") or {})
    if use == "default":
        for field in ("edit_budget", "max_evidence_chars", "objective"):
            if field in merged_cfg and merged_cfg[field] is None:
                merged_cfg.pop(field)
    if getattr(entry_mod, "RETIRES_ORCHESTRATOR_SEED", False):
        merged_cfg.pop("seed", None)
    result["orchestrator"] = {
        "use": use,
        "config": entry_mod.normalize_config(merged_cfg),
        "operators": filtered_ops,
    }
    counts = result["evaluation"]["benchmark"].get("config", {}).get("counts") or {}
    rollout = filtered_ops.get("rollout") or {}
    is_epoch_rollout = isinstance(rollout, dict) and (
        (rollout.get("module"), rollout.get("name"))
        == ("corsi.orchestration.operator.rollout.epoch_batch", "EpochBatchSampler")
        or rollout.get("use") == "epoch_batch_sampler"
    )
    if is_epoch_rollout and isinstance(counts.get("train"), int):
        rcfg = rollout.get("config") or {}
        batch_size = rcfg.get("batch_size", 1)
        num_epochs = rcfg.get("num_epochs", 1)
        if (overrides.get("loop") or {}).get("max_attempts") is None:
            result["loop"]["max_attempts"] = num_epochs * ((counts["train"] + batch_size - 1) // batch_size)
    if (result["loop"].get("max_attempts") or 0) == 0 and (overrides.get("loop") or {}).get("max_attempts") != 0:
        result["loop"]["max_attempts"] = 1
    scope = result.get("scope") or {}
    if not scope and evo:
        scope = {}
    if "editable" not in scope and "editable_components" in evo:
        scope["editable"] = deepcopy(evo["editable_components"])
    if "readonly" not in scope:
        scope["readonly"] = deepcopy(evo.get("readonly_components", []))
    scope_override = overrides.get("scope") or {}
    if "modules" not in scope and evo.get("modules") and "editable" not in scope_override:
        scope["modules"] = deepcopy(evo["modules"])
    if scope:
        result["scope"] = scope
    return result


def compose_descriptor(descriptor, *, base_dir=None):
    """Compose a test descriptor dict into a validated canonical Agent dict."""
    from corsi.application.recipe.composition import _limits

    if not isinstance(descriptor, dict) or "harness" not in descriptor:
        return deepcopy(descriptor)
    anchor = Path(base_dir) if base_dir is not None else ROOT
    harness_path = (anchor / descriptor["harness"]).resolve()
    dataset_path = (anchor / descriptor["dataset"]).resolve()
    method_path = (anchor / descriptor["method"]).resolve()

    harness_doc = _read_yaml(harness_path)
    dataset_doc = _read_yaml(dataset_path)
    method_doc = _read_yaml(method_path)
    method_id = method_doc.get("id") or method_path.stem

    base_raw = deepcopy(harness_doc["config"])
    base_raw.pop("schema_version", None)
    base_raw.pop("training", None)
    base_evo = deepcopy(base_raw.pop("evolution", {}) or {})
    bench_raw = _resolve_relative_dataset(dataset_doc["benchmark"], dataset_path.parent)
    bench_name = bench_raw.get("use")

    bench_patch = deepcopy((harness_doc.get("benchmarks") or {}).get(bench_name) or {})
    method_patch = deepcopy((harness_doc.get("methods") or {}).get(method_id) or {})

    merged = _deep_merge(base_raw, bench_patch)
    merged = _deep_merge(merged, {"loop": method_doc.get("loop") or {}})
    merged = _deep_merge(merged, {k: v for k, v in method_patch.items() if k != "evolution"})

    evo_raw = _deep_merge(base_evo, method_patch.get("evolution") or {})
    evo_raw = _deep_merge(evo_raw, method_doc.get("evolution") or {})

    agent_raw = merged.pop("agent", {})
    target = {"kind": "agent"}
    for key in ("backend", "environment", "resources", "components", "components_file"):
        if key in agent_raw:
            target[key] = agent_raw[key]
    if "system_prompt" in merged:
        target["system_prompt"] = merged.pop("system_prompt")
    if "target" in agent_raw:
        target["runtime"] = agent_raw["target"]

    base_ops = deepcopy((merged.get("orchestrator") or {}).get("operators") or {})
    for stage in ("diagnose", "optimize"):
        if isinstance(base_ops.get(stage), dict):
            base_ops[stage].pop("config", None)
    result = {
        "name": descriptor.get("name") or f"{target['backend']}-{bench_name}-{method_id}",
        "target": target,
        "worker": agent_raw.get("worker") or {},
        "orchestrator": {
            "config": {},
            "operators": base_ops,
        },
        "loop": merged.get("loop") or {},
        "evaluation": {"benchmark": bench_raw, **(merged.get("evaluation") or {})},
    }
    mode = descriptor.get("mode", "evolution")
    merged_method = _deep_merge(method_doc, {"evolution": evo_raw})
    if mode == "evolution" and "max_evidence_chars" in evo_raw:
        result["orchestrator"]["config"].setdefault("max_evidence_chars", evo_raw["max_evidence_chars"])
    if mode == "evolution" and method_id == "gepa":
        result["loop"]["max_attempts"] = 4 if bench_raw.get("config", {}).get("counts") else 2
    elif mode == "evolution" and method_id == "ace":
        counts = bench_raw.get("config", {}).get("counts") or {}
        if counts.get("train"):
            result["loop"]["max_attempts"] = counts["train"]
    result = _apply_mode_and_policy(result, merged_method, method_id, mode, descriptor)
    _limits(result)
    return result


def entry(benchmark="searchqa", method="component", mode="evolution", harness="liteagent", dataset="sampled"):
    if benchmark in ("hotpotqa", "nq", "triviaqa", "musique"):
        dataset = "local"
    return dict(
        name=f"{harness}-{benchmark}-{method}-{mode}",
        harness=str(
            PROJECT
            / "tests/fixtures/experiment-composition/harness"
            / ("liteagent-runtime.yaml" if harness == "liteagent" else "jiuwenswarm.yaml")
        ),
        dataset=str(ROOT / "datasets" / dataset / (benchmark + ".yaml")),
        method=str(ROOT / "evolution-policies" / (method + ".yaml")),
        mode=mode,
    )


def configuration(
    benchmark="searchqa",
    method="component",
    mode="evolution",
    harness="liteagent",
    dataset="sampled",
    overrides=None,
):
    from corsi.application.experiment import load_experiment

    descriptor = entry(benchmark, method, mode, harness, dataset)
    if overrides:
        descriptor["overrides"] = overrides
    composed = compose_descriptor(descriptor)
    resolved = load_experiment(PROJECT / "tests/fixtures/offline.yaml", content=yaml.safe_dump(composed).encode())
    return resolved["config"]


def write_config(
    path,
    *,
    benchmark="searchqa",
    method="component",
    mode="evolution",
    harness="liteagent",
    dataset="sampled",
    overrides=None,
    legacy=False,
):
    del legacy
    path = Path(path)
    value = configuration(benchmark, method, mode, harness, dataset, overrides)
    write_single_config(path, value)
    return path


def write_single_config(path, value):
    """Materialize a canonical configuration YAML on disk."""
    from corsi.application.experiment import load_experiment
    from tests.unit_tests.run.experiment_fixture_materialization import portable_experiment

    path = Path(path)
    composed = compose_descriptor(value, base_dir=path.parent)
    resolved = load_experiment(path, content=yaml.safe_dump(composed).encode("utf-8"))
    config = portable_experiment(resolved, path)
    path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return config
