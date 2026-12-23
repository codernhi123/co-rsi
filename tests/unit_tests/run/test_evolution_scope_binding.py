# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Reject Scope expansion and enforce evolution capabilities during assembly."""

from dataclasses import replace

import pytest
import yaml

from corsi.application.experiment import ExperimentError, load_experiment
from corsi.harness.registry import HARNESSES, harness
from tests.unit_tests.run.experiment_configurations import configuration, write_config, write_single_config


@pytest.mark.parametrize(
    "override,reason",
    [
        (
            dict(scope=dict(readonly=["prompt"])),
            "Editable and readonly resources must be disjoint",
        ),
    ],
    ids=("overlapping-scope",),
)
def test_restricted_evolution_cannot_expand_reads_or_writes(tmp_path, override, reason):
    path = write_config(tmp_path / "invalid.yaml", harness="jiuwenswarm", dataset="sampled")
    config = yaml.safe_load(path.read_text())
    for section, patch in override.items():
        config[section].update(patch)
    path.write_text(yaml.safe_dump(config))
    with pytest.raises(ExperimentError, match=reason):
        load_experiment(path)


def test_registered_capability_is_required_even_for_a_valid_policy(monkeypatch, tmp_path):
    monkeypatch.setitem(HARNESSES, "jiuwenswarm", replace(harness("jiuwenswarm"), evolution_profiles=()))
    with pytest.raises(ValueError, match="not enabled for evolution"):
        load_experiment(write_config(tmp_path / "evolution.yaml", harness="jiuwenswarm", dataset="sampled"))
    baseline = configuration(mode="baseline", harness="jiuwenswarm", dataset="sampled")
    baseline.pop("scope", None)
    path = tmp_path / "baseline.yaml"
    write_single_config(path, baseline)
    assert load_experiment(path)["config"]["loop"]["max_attempts"] == 0


@pytest.mark.parametrize(
    "declarations",
    [{"prompt": ["prompts/**"]}],
)
def test_legacy_text_baseline_cannot_expand_the_trusted_resource_declaration(tmp_path, declarations):
    path = tmp_path / "invalid.yaml"
    write_config(path, mode="baseline", harness="jiuwenswarm", dataset="sampled")
    config = yaml.safe_load(path.read_text())
    config["target"].update(resources="text", components=declarations)
    config["target"]["runtime"]["prompt_profile"] = "qa_text_v1"
    config["scope"] = dict(editable=["prompt"], readonly=[], modules={})
    config["orchestrator"]["operators"] = {}
    path.write_text(yaml.safe_dump(config))
    with pytest.raises(ValueError, match="text resources"):
        load_experiment(path)


def test_scope_compiles_editable_readonly_and_protected_resources():
    from corsi.application.evolution import compile_policy

    declarations = {"prompt": ["prompts/system.md"], "skill": ["skills/**"], "config": ["agent.yaml"]}
    profile = dict(
        target=dict(resources="resources", runtime={}),
        orchestrator=dict(use="default", operators={}),
        scope=dict(editable=["prompt"], readonly=["skill", "config"]),
    )
    backend = harness("jiuwenswarm")
    scope, _ = compile_policy(
        profile,
        backend.no_access,
        declarations,
        instruction_file=backend.instruction_file,
        evolution_paths=backend.evolution_paths,
        backend="jiuwenswarm",
    )
    assert scope["editable"] == ["prompts/system.md"]
    assert set(scope["readonly"]) == {"skills/**", "agent.yaml"}
    assert scope["no_access"] == list(backend.no_access)
