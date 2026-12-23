# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""YAML scopes and actual native resource selection, independent of Skill names."""

import pytest
import yaml

from corsi.application.experiment import plan_experiment
from corsi.harness.jiuwenswarm import materialize_benchmark, resource_components, validate_components
from tests.unit_tests.run.experiment_configurations import write_config


def test_materialization_and_native_selection_are_separate_from_yaml_scope(tmp_path):
    source = materialize_benchmark(tmp_path / "source", profile="resources")
    agent = yaml.safe_load((source / "agent.yaml").read_text())
    assert agent["tools"] == ["read_file"]
    assert agent["skills"] == sorted(p.parent.name for p in (source / "skills").glob("*/SKILL.md"))
    assert yaml.safe_load((source / "components.yaml").read_text()) == resource_components("resources")


@pytest.mark.parametrize("kind", ["joint"])
def test_same_public_harness_compiles_yaml_editable_readonly_and_modules(tmp_path, monkeypatch, kind):
    monkeypatch.setattr(
        "corsi.harness.jiuwenswarm.environment.load_environment",
        lambda _: dict(backend="jiuwenswarm", source_dir=str(tmp_path), python_executable="python"),
    )
    policies = dict(
        joint=dict(
            editable=["prompt", "skill", "config"],
            readonly=[],
            modules=dict(
                reasoning=["prompts/system.md", "skills/format_rules/SKILL.md"],
                selection=["agent.yaml"],
            ),
        ),
        prompt=dict(
            editable=["prompt"],
            readonly=["skill"],
            modules=dict(instruction=["prompts/system.md"]),
        ),
        skill=dict(
            editable=["skill"],
            readonly=["prompt"],
            modules=dict(format=["skills/format_rules/SKILL.md"]),
        ),
    )
    policy = policies[kind]
    path = write_config(
        tmp_path / "entry.yaml",
        harness="jiuwenswarm",
        dataset="sampled",
        overrides=dict(scope=policy),
    )
    config = yaml.safe_load(path.read_text())
    config["scope"].update(policy)
    path.write_text(yaml.safe_dump(config))
    plan = plan_experiment(path, tmp_path / "not-created")
    scope = plan["recipe"]["scope"]
    expected = dict(
        joint=["agent.yaml", "prompts/system.md", "skills/format_rules/SKILL.md"],
        prompt=["prompts/system.md"],
        skill=["skills/format_rules/SKILL.md"],
    )[kind]
    assert scope["editable"] == expected
    assert scope["readonly"] == dict(joint=[], prompt=["skills/**"], skill=["prompts/**"])[kind]
    assert set(scope["no_access"]) == {"components.yaml", "config/**"}
    assert plan["profile"]["runtime"]["prompt_profile"] == "qa_skill_v1"
    assert (
        plan["recipe"]["orchestrator"]["operators"]["optimize"]["config"]["resource_validator"]
        == "corsi.harness.jiuwenswarm:validate_agent"
    )
    assert not (tmp_path / "not-created").exists()


def test_old_text_scope_does_not_gain_skill_edits():
    assert validate_components({"prompt": ["prompts/system.md"]}, "text") == {"prompt": ["prompts/system.md"]}
    with pytest.raises(ValueError, match="text resources"):
        validate_components(resource_components("resources"), "text")


@pytest.mark.parametrize("path", ["components.yaml"])
def test_declaring_unloaded_or_protected_resources_fails_before_execution(path):
    with pytest.raises(ValueError):
        validate_components({"extra": [path]}, "resources")
