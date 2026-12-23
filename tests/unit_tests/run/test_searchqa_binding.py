# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Source-preserving SearchQA preparation and two intentionally distinct scorers."""

import json

import yaml

from corsi.adapters.benchmark.registry import BENCHMARKS
from corsi.adapters.benchmark.searchqa import data as data
from corsi.application.experiment import load_experiment, prepare_experiment
from tests.support.benchmark_sources import searchqa_source as searchqa_source_fixture


def test_yaml_prepare_compiles_existing_recipe_and_standalone_configuration(searchqa_source, tmp_path, monkeypatch):
    monkeypatch.setenv("WORKER_MODEL_NAME", "offline")
    monkeypatch.setattr(data, "sources", lambda *args, **kwargs: searchqa_source)
    from tests.unit_tests.run.experiment_profiles import fixture_source_plan

    fixture_source_plan(monkeypatch, data.definition(), searchqa_source)
    config = tmp_path / "experiment.yaml"
    from tests.unit_tests.run.experiment_configurations import write_config

    write_config(
        config,
        benchmark="searchqa",
        dataset="sampled",
        overrides=dict(benchmark=dict(config=dict(counts=dict(train=2, val=2, test=3)))),
    )
    prepared = prepare_experiment(config, tmp_path / "prepared", offline=True, dataset_cache=searchqa_source.parent)
    recipe = yaml.safe_load(prepared.read_text())
    assert recipe["evaluation"]["benchmark"] == dict(
        use="searchqa",
        variant="skillopt-hard-f1",
        config=dict(source="skillopt2000", manifest="dataset/manifest.json"),
    )
    assert set(recipe["scope"]["editable"]) == {
        "prompts/system.md",
        "skills/main/SKILL.md",
        "tools/shell.py",
        "runtime/agent.py",
        "agent.yaml",
    }
    assert recipe["loop"]["budget"]["token_limit"] is None
    standalone = load_experiment(prepared.parent / "resolved-experiment.yaml")
    traced = json.loads((prepared.parent / "resolved-experiment.json").read_text())
    assert standalone["config"] == traced["config"] == load_experiment(config)["config"]
    assert standalone["sha256"] == traced["sha256"]
    assert data.verify_dataset(prepared.parent / "dataset/manifest.json")["counts"] == dict(train=2, val=2, test=3)
    assert not (prepared.parent / "source/dataset").exists()


def test_ace_defers_its_inner_searchqa_manifest_until_preparation(searchqa_source, tmp_path, monkeypatch):
    monkeypatch.setattr(data, "sources", lambda *args, **kwargs: searchqa_source)
    from corsi.application.experiment import prepare_validated_experiment, validate_experiment
    from tests.unit_tests.run.experiment_configurations import write_config
    from tests.unit_tests.run.experiment_profiles import fixture_source_plan

    fixture_source_plan(monkeypatch, data.definition(), searchqa_source)
    config = write_config(
        tmp_path / "ace.yaml",
        method="ace",
        overrides=dict(benchmark=dict(config=dict(counts=dict(train=1, val=1, test=1)))),
    )
    destination = tmp_path / "not-prepared"
    plan = validate_experiment(config, destination, offline=True, dataset_cache=searchqa_source.parent)
    assert not destination.exists()
    reference = plan["recipe"]["evaluation"]["benchmark"]
    assert set(reference) == {"module", "name", "config"}
    assert reference["module"] == "corsi.algorithm.ace.reflection_grading"
    assert reference["name"] == "ACEReflectionBenchmark"
    assert "ace-reflection" not in BENCHMARKS
    assert reference["config"]["benchmark"]["variant"] == "skillopt-hard-f1"
    assert {
        "field": "evaluation.benchmark.config.benchmark.config.manifest",
        "kind": "file",
        "path": str(destination / "dataset/manifest.json"),
    } in plan["generated_resources"]

    prepared = prepare_validated_experiment(plan, destination, offline=True, dataset_cache=searchqa_source.parent)
    assert yaml.safe_load(prepared.read_text())["evaluation"]["benchmark"] == reference
    assert data.verify_dataset(destination / "dataset/manifest.json")["counts"] == dict(train=1, val=1, test=1)


__all__ = ["searchqa_source_fixture"]
