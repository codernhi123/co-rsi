# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Materialize canonical experiment inputs and rebase path references for tests."""

import os
from copy import deepcopy
from pathlib import Path

import yaml


def _rebase_path(owner, key, directory):
    if not isinstance(owner, dict):
        return
    value = owner.get(key)
    if value is not None and Path(value).is_absolute():
        owner[key] = os.path.relpath(value, directory)


def portable_experiment(resolved, destination):
    """Materialize effective canonical bindings and rebase filesystem input paths."""
    from corsi.application.evolution import compile_policy
    from corsi.application.harness import resource_declaration
    from corsi.harness.registry import harness
    from corsi.orchestration.assembly import load

    raw = resolved["config"] if isinstance(resolved, dict) and "config" in resolved else resolved
    config = deepcopy(raw)
    target = config["target"]
    selected = harness(target["backend"])
    flow = config["orchestrator"]
    use = flow.setdefault("use", "default")
    if use != "evaluation" and config.get("scope") is not None:
        _, operators = compile_policy(
            config,
            selected.no_access,
            resource_declaration(
                selected,
                target.get("components"),
                profile=target.get("resources", "text"),
                runtime=target.get("runtime"),
            ),
            instruction_file=selected.instruction_file,
            evolution_paths=selected.evolution_paths,
            backend=target["backend"],
        )
        flow["operators"] = operators
    flow["config"] = load(use).normalize_config(flow.get("config", {}))
    directory = Path(destination).resolve().parent
    _rebase_path(target, "environment", directory)
    _rebase_path(config.get("worker"), "environment", directory)
    _rebase_path(config.get("loop", {}).get("budget"), "price_file", directory)
    splits = ((config.get("evaluation") or {}).get("benchmark") or {}).get("config", {}).get("splits", {})
    for split, path in splits.items():
        splits[split] = os.path.relpath(path, directory)
    return config


def write_fixture(source, destination):
    """Load either a descriptor YAML or canonical YAML and write a standalone canonical YAML."""
    from corsi.application.experiment import load_experiment
    from tests.unit_tests.run.experiment_configurations import compose_descriptor

    source_path = Path(source)
    raw = yaml.safe_load(source_path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and {"harness", "dataset", "method"} & raw.keys():
        canonical = compose_descriptor(raw, base_dir=source_path.parent)
        resolved = load_experiment(destination, content=yaml.safe_dump(canonical).encode("utf-8"))
    else:
        resolved = load_experiment(source_path)
    value = portable_experiment(resolved, destination)
    Path(destination).write_text(yaml.safe_dump(value, sort_keys=False), encoding="utf-8")
    return destination
