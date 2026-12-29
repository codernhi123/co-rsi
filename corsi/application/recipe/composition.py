# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""YAML document reading, path resolution, timeout limits, and frozen archive checks."""

import hashlib
import json
from copy import deepcopy
from pathlib import Path

import yaml

from corsi.application.experiment import ExperimentError, _no_secrets
from corsi.application.recipe.loader import run_mode
from corsi.substrate.configuration import json_copy
from corsi.substrate.yaml_config import load_configuration


def read_document(path, *, check_secrets=True, content=None, limit_kib=1024):
    """Read and parse one configuration YAML mapping without resolving external paths."""
    try:
        resolved = Path(path).resolve(strict=content is None)
        raw = resolved.read_bytes() if content is None else content
    except OSError as exc:
        raise ExperimentError("Experiment configuration file is missing or unreadable") from exc
    if len(raw) > limit_kib * 1024:
        raise ExperimentError(f"Experiment YAML exceeds size limit of {limit_kib} KiB")
    try:
        value = json_copy(load_configuration(raw))
    except yaml.YAMLError as exc:
        detail = getattr(exc, "problem", None)
        suffix = f": {detail}" if detail else ""
        raise ExperimentError(f"Invalid experiment YAML: {resolved.name}{suffix}") from exc
    except (TypeError, ValueError, RecursionError) as exc:
        raise ExperimentError("Invalid experiment YAML: " + resolved.name) from exc
    if not isinstance(value, dict):
        raise ExperimentError("Experiment must be a mapping")
    if check_secrets:
        _no_secrets(value)
    return resolved, value, dict(path=str(resolved), sha256=hashlib.sha256(raw).hexdigest())


def _reference(value, owner):
    if not isinstance(value, str) or not value.strip():
        raise ExperimentError("References must be nonempty file paths")
    return (owner.parent / value).resolve()


def _paths(value, owner, sources):
    """Resolve declared relative filesystem paths relative to the owner YAML file."""
    value = deepcopy(value)
    target = value.get("target")
    if isinstance(target, dict) and target.get("kind") == "agent":
        if "components_file" in target:
            from corsi.harness.components import read_yaml, rules

            if "components" in target:
                raise ExperimentError("Use components_file OR components mapping")
            path = _reference(target.pop("components_file"), owner).resolve(strict=True)
            raw = path.read_bytes()
            if len(raw) > 65536:
                raise ExperimentError("Component declaration exceeds size limit")
            target["components"] = rules(read_yaml(raw))
            sources.append(dict(path=str(path), sha256=hashlib.sha256(raw).hexdigest()))
        from corsi.application.harness import legacy_container_environment

        if target.get("environment") is not None and not legacy_container_environment(target):
            target["environment"] = str(_reference(target["environment"], owner).resolve())
        if target.get("seed") is not None:
            target["seed"] = str(_reference(target["seed"], owner).resolve())
    worker = value.get("worker")
    if isinstance(worker, dict) and worker.get("environment") is not None:
        worker["environment"] = str(_reference(worker["environment"], owner).resolve())
    budget = value.get("loop", {}).get("budget", {}) if isinstance(value.get("loop", {}), dict) else {}
    if isinstance(budget, dict) and budget.get("price_file") is not None:
        budget["price_file"] = str(_reference(budget["price_file"], owner).resolve())
    evaluation = value.get("evaluation")
    benchmark = evaluation.get("benchmark") if isinstance(evaluation, dict) else None
    if isinstance(benchmark, dict):
        from corsi.adapters.benchmark.binding import resolve_input_paths

        resolve_input_paths(benchmark, owner.parent)
    return value


def _limits(config):
    evaluation, loop = config["evaluation"], config["loop"]
    benchmark = evaluation["benchmark"]["config"]
    counts = benchmark.get("counts")
    if counts is None:
        # Explicit task lists have no sampling counts. Each repetition consumes
        # a separate execution and grading budget in the same evaluation.
        ids = benchmark.get("task_ids")
        repetitions = evaluation.get("repetitions", 1)
        size = len(ids) * repetitions if isinstance(ids, list) and type(repetitions) is int else 0
        counts = dict(train=0, val=0, test=size)
    from corsi.adapters.benchmark.pinned_data import full_pool

    if full_pool(counts):
        return
    runtime = config["target"].get("runtime") or {}
    per_task = evaluation.get("execution_timeout") or runtime.get("timeout", 120) + 120
    grading = evaluation.get("grading_timeout") or 10
    complete = max(counts.values()) * (per_task + grading) + 60
    if evaluation.get("total_timeout") is None:
        evaluation["total_timeout"] = complete
    if loop.get("stage_timeout") is None:
        if loop["max_attempts"] == 0:
            loop["stage_timeout"] = complete
            return
        search = (config.get("orchestrator") or {}).get("config", {})
        worker_time = (config.get("worker") or {}).get("timeout", 600)
        loop["stage_timeout"] = max(
            complete,
            (counts["train"] + counts["val"]) * (per_task + grading)
            + worker_time * (search.get("debugger_max_tasks", 0) + 4)
            + 60,
        )


def verify_frozen(resolved, config):
    """Verify frozen metadata/configuration without reopening original references."""
    wire = resolved.get("config")
    if not isinstance(wire, dict) or not isinstance(config, dict):
        raise ExperimentError("Frozen execution configuration must be a mapping")
    raw = json.dumps(wire, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
    expected = hashlib.sha256(raw).hexdigest()
    if resolved.get("sha256") != expected:
        raise ExperimentError("Frozen experiment configuration or selection changed; use a new output directory")
    if config != wire:
        raise ExperimentError("Frozen experiment metadata and configuration differ")
    return True


def validate_action(resolved, action):
    """Validate CLI action against the derived run mode."""
    run_mode(resolved["config"])
    return True
