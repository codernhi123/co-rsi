# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared orchestrator preset discovery, expansion, and provenance helpers."""

from __future__ import annotations

from copy import deepcopy
from importlib.resources import files

import yaml

from corsi.contracts.methods import METHOD_FLOWS
from corsi.orchestration.scope_limit import ALGORITHM_RECIPES, load_scope_limit, validate_scope_limit_declaration
from corsi.substrate.yaml_config import load_configuration

GA_ALGORITHMS = frozenset({"gepa", "ace", "ahe", "opro", "rrsi", "skillopt"})


def available_presets() -> tuple[str, ...]:
    """Return sorted algorithm preset names that declare a recipe.yaml."""
    found: list[str] = []
    algo_root = files("corsi.algorithm")
    for name in sorted(set(ALGORITHM_RECIPES.values())):
        if algo_root.joinpath(name, "recipe.yaml").is_file():
            found.append(name)
    return tuple(found)


def preset_maturity(name: str) -> str:
    """Return 'GA' or 'Experimental' for a preset algorithm name."""
    return "GA" if name in GA_ALGORITHMS else "Experimental"


def load_preset_recipe(name: str) -> dict:
    """Load and validate an algorithm's packaged recipe.yaml overlay."""
    presets = available_presets()
    if not isinstance(name, str) or name not in presets:
        choices = ", ".join(presets)
        raise ValueError(f"orchestrator.preset: unknown preset {name!r} (available: {choices})")
    resource = files("corsi.algorithm").joinpath(name, "recipe.yaml")
    try:
        doc = load_configuration(resource.read_bytes())
    except (OSError, yaml.YAMLError, ValueError) as exc:
        raise ValueError(f"Cannot load algorithm preset {name!r}: {exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("orchestrator"), dict):
        raise ValueError(f"corsi/algorithm/{name}/recipe.yaml must define orchestrator")
    limit = load_scope_limit(doc["orchestrator"].get("use"))
    if limit is None and "scope_limit" in doc:
        limit = validate_scope_limit_declaration(doc["scope_limit"], source=f"{name}.scope_limit")
    return {
        "preset": name,
        "maturity": preset_maturity(name),
        "scope_limit": limit,
        "orchestrator": deepcopy(doc["orchestrator"]),
        "loop": deepcopy(doc.get("loop") or {}),
    }


def _merge_preset_dict(base: dict, override: dict, prefix: str, source: str, provenance: dict[str, str]) -> dict:
    result = deepcopy(base)
    for key, val in override.items():
        path = f"{prefix}.{key}"
        if isinstance(val, dict) and isinstance(result.get(key), dict):
            result[key] = _merge_preset_dict(result[key], val, path, source, provenance)
        else:
            result[key] = deepcopy(val)
            provenance[path] = "user"
    for key, val in base.items():
        path = f"{prefix}.{key}"
        if isinstance(val, dict) and isinstance(result.get(key), dict):
            continue
        provenance.setdefault(path, source)
    return result


def _merge_preset_operators(
    base_ops: dict,
    user_ops: dict,
    preset: str,
    provenance: dict[str, str],
) -> dict:
    source = f"preset:{preset}"
    merged: dict = {}
    for stage, binding in base_ops.items():
        if stage in user_ops and isinstance(user_ops[stage], dict):
            user_stage = user_ops[stage]
            replaces_impl = any(key in user_stage for key in ("use", "module", "name"))
            if replaces_impl:
                merged[stage] = deepcopy(user_stage)
                provenance[f"orchestrator.operators.{stage}"] = "user"
            else:
                merged[stage] = _merge_preset_dict(
                    binding, user_stage, f"orchestrator.operators.{stage}", source, provenance
                )
        else:
            merged[stage] = deepcopy(binding)
            provenance[f"orchestrator.operators.{stage}"] = source
    for stage, binding in user_ops.items():
        if stage not in merged:
            merged[stage] = deepcopy(binding)
            provenance[f"orchestrator.operators.{stage}"] = "user"
    return merged


def _adapt_ahe_agent_preset(
    preset_ops: dict,
    user_ops: dict,
    doc: dict,
    provenance: dict[str, str],
) -> dict:
    optimize_override = user_ops.get("optimize") if isinstance(user_ops, dict) else None
    has_custom_opt = isinstance(optimize_override, dict) and bool(
        optimize_override.keys() & {"use", "module", "name"}
    )
    if not has_custom_opt and isinstance(preset_ops.get("optimize"), dict):
        opt = deepcopy(preset_ops["optimize"])
        cfg = dict(opt.get("config") or {})
        cfg.pop("agent", None)
        cfg.pop("timeout", None)
        preset_ops["optimize"] = {"use": "ahe_liteagent_mutator", "config": cfg}
    worker = doc.setdefault("worker", {})
    if isinstance(worker, dict):
        if "backend" not in worker:
            worker["backend"] = "liteagent"
            provenance["worker.backend"] = "preset:ahe"
        if "operations" not in worker:
            worker["operations"] = ["ask", "edit"]
            provenance["worker.operations"] = "preset:ahe"
    return preset_ops


def _preset_max_attempts(preset: str, flow_config: dict, counts: dict, preset_loop: dict) -> int:
    fallback = int(preset_loop.get("max_attempts", 1) or 1)
    if not isinstance(counts, dict) or not counts.get("train"):
        return fallback
    if counts.get("train") == "all":
        return fallback
    if preset in ("ace", "skillopt", "evo_harness"):
        batch_size = max(1, int(flow_config.get("batch_size") or 1))
        num_epochs = max(1, int(flow_config.get("num_epochs") or 1))
        steps = num_epochs * ((int(counts["train"]) + batch_size - 1) // batch_size)
        return min(steps, fallback) if fallback else steps
    return fallback


def expand_preset_mapping(
    doc: dict,
    provenance: dict[str, str],
    *,
    is_agent: bool = True,
) -> tuple[dict, dict | None]:
    """Expand ``orchestrator.preset`` into canonical ``use``/``config``/``operators`` + ``loop``."""
    orchestrator = doc.get("orchestrator")
    if not isinstance(orchestrator, dict) or "preset" not in orchestrator:
        return doc, None

    preset = orchestrator.pop("preset")
    if "module" in orchestrator or "name" in orchestrator:
        raise ValueError("orchestrator.preset cannot be combined with orchestrator.module/name")
    loaded = load_preset_recipe(preset)
    provenance["orchestrator.preset"] = "user"
    source = f"preset:{preset}"

    expected_use = loaded["orchestrator"]["use"]
    user_use = orchestrator.get("use")
    if user_use is not None and user_use != expected_use:
        raise ValueError(
            f"orchestrator.use {user_use!r} conflicts with preset {preset!r} (expects {expected_use!r})"
        )
    if "use" in orchestrator:
        provenance["orchestrator.use"] = "user"
    else:
        orchestrator["use"] = expected_use
        provenance["orchestrator.use"] = source

    base_config = loaded["orchestrator"].get("config") or {}
    user_config = orchestrator.get("config")
    if user_config is not None and not isinstance(user_config, dict):
        raise ValueError("orchestrator.config must be a mapping")
    merged_config = _merge_preset_dict(
        base_config, user_config or {}, "orchestrator.config", source, provenance
    )
    if preset == "ace" and is_agent:
        merged_config.setdefault("mode", "offline")
        provenance.setdefault("orchestrator.config.mode", source)
    orchestrator["config"] = merged_config

    base_ops = deepcopy(loaded["orchestrator"].get("operators") or {})
    user_ops = orchestrator.get("operators")
    if user_ops is not None and not isinstance(user_ops, dict):
        raise ValueError("orchestrator.operators must be a mapping")
    if preset == "ahe" and is_agent:
        base_ops = _adapt_ahe_agent_preset(base_ops, user_ops or {}, doc, provenance)
    orchestrator["operators"] = _merge_preset_operators(base_ops, user_ops or {}, preset, provenance)

    preset_loop = deepcopy(loaded["loop"])
    if is_agent:
        counts = (((doc.get("evaluation") or {}).get("benchmark") or {}).get("config") or {}).get("counts") or {}
        preset_loop.setdefault(
            "max_attempts",
            _preset_max_attempts(preset, merged_config, counts, loaded["loop"]),
        )
        if counts and "max_attempts" not in (doc.get("loop") or {}):
            preset_loop["max_attempts"] = _preset_max_attempts(preset, merged_config, counts, loaded["loop"])
    user_loop = doc.get("loop")
    if user_loop is None:
        user_loop = {}
    if not isinstance(user_loop, dict):
        raise ValueError("loop must be a mapping")
    doc["loop"] = _merge_preset_dict(preset_loop, user_loop, "loop", source, provenance)

    return doc, {
        "preset": preset,
        "maturity": loaded["maturity"],
        "strategy": preset if preset in METHOD_FLOWS else expected_use,
        "orchestrator_use": expected_use,
        "scope_limit": loaded["scope_limit"],
    }
