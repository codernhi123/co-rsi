# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Registered names enter the same validation path as explicit implementations."""

import copy

import pytest
import yaml

from corsi.kernel.recipe import RecipeError, load_recipe, normalize_recipe
from corsi.orchestration.registry import OperatorRegistry, builtin_registry


def test_short_and_explicit_yaml_and_python_are_equivalent(recipe_config, tmp_path, request):
    short = copy.deepcopy(recipe_config)
    explicit = copy.deepcopy(recipe_config)
    for stage, reference in list(short["orchestrator"]["operators"].items()):
        entry = builtin_registry().resolve(stage, reference["use"])
        config = short["orchestrator"]["operators"][entry.stage].get("config", {})
        short["orchestrator"]["operators"][entry.stage] = dict(use=entry.name, config=config)
        explicit["orchestrator"]["operators"][entry.stage] = dict(
            module=entry.module, name=entry.implementation, config=config
        )
    original = copy.deepcopy(short)
    expected = normalize_recipe(explicit, base_dir=tmp_path, registry=OperatorRegistry())
    # Keep one real worker normalization as an independent oracle for the fixture.
    request.getfixturevalue("configuration_checks")
    python = normalize_recipe(short, base_dir=tmp_path)
    path = tmp_path / "recipe.yaml"
    path.write_text(yaml.safe_dump(short))
    loaded = load_recipe(path)
    assert loaded.config == python.config == expected.config
    assert loaded.implementations == python.implementations == expected.implementations
    assert loaded.input_resources == python.input_resources == expected.input_resources
    assert short == original
    assert all("use" not in item for item in loaded.config["orchestrator"]["operators"].values())
    assert not (tmp_path / "prepare.log").exists()
    assert not (tmp_path / "model.jsonl").exists()


def test_bad_references_fail_before_component_execution(recipe_config, tmp_path, monkeypatch):
    def unexpected_executor(*args, **kwargs):
        raise AssertionError("Invalid references must fail before component checks")

    monkeypatch.setattr("corsi.kernel.recipe.ProcessExecutor", unexpected_executor)
    for reference, path in (
        ({"use": "unknown"}, "use"),
        ({"use": "simple_hillclimb_gate"}, "use"),
        ({"use": None}, "use"),
        ({"use": ""}, "use"),
        ({"use": "greedy_best", "name": "GreedyBest"}, "use"),
        ({"use": "greedy_best", "module": ""}, "use"),
        ({"use": "greedy_best", "extra": True}, "extra"),
        ({"use": "greedy_best", "config": []}, "config"),
        ({"name": "greedy_best"}, "module"),
        ({"module": "", "name": "GreedyBest"}, "module"),
    ):
        cfg = copy.deepcopy(recipe_config)
        cfg["orchestrator"]["operators"]["select"] = reference
        with pytest.raises(RecipeError) as raised:
            normalize_recipe(cfg, base_dir=tmp_path)
        assert [error["path"] for error in raised.value.errors] == [f"orchestrator.operators.select.{path}"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["seed"]


def test_custom_registry_is_not_implicitly_merged(recipe_config, tmp_path):
    recipe_config["orchestrator"]["operators"]["select"] = {"use": "greedy_best"}
    with pytest.raises(RecipeError, match="operators.select.use"):
        normalize_recipe(recipe_config, base_dir=tmp_path, registry=OperatorRegistry())


def test_shorthand_is_only_for_operators(recipe_config, tmp_path):
    """An operator short name cannot select a component from another registry."""
    for location in ("target", "benchmark", "client"):
        cfg = copy.deepcopy(recipe_config)
        parent, key = {
            "target": (cfg["target"], "adapter"),
            "benchmark": (cfg["evaluation"], "benchmark"),
            "client": (cfg["worker"], "client"),
        }[location]
        parent[key] = {"use": "greedy_best"}
        error_path, reason = {
            "target": ("target.adapter.use", "Unknown field"),
            "benchmark": ("evaluation.benchmark", "Unknown registered benchmark: greedy_best"),
            "client": ("worker.client.use", "Unknown field"),
        }[location]
        with pytest.raises(RecipeError, match=reason) as raised:
            normalize_recipe(cfg, base_dir=tmp_path)
        assert [error["path"] for error in raised.value.errors] == [error_path]


@pytest.mark.parametrize(
    "stage,module,implementation,config,error",
    [
        ("select", "missing_plugin", "Select", {}, "Component check failed"),
        (
            "diagnose",
            "tests.unit_tests.kernel.recipe_checks",
            "UnsupportedDiagnose",
            {},
            "Required capabilities",
        ),
    ],
)
@pytest.mark.unit
@pytest.mark.usefixtures("configuration_checks")
def test_registration_does_not_bypass_component_checks(
    recipe_config, tmp_path, stage, module, implementation, config, error
):
    registry = builtin_registry()
    registry.register(stage, "custom", module=module, implementation=implementation)
    assert registry.resolve(stage, "custom").module == module
    recipe_config["orchestrator"]["operators"][stage] = dict(use="custom", config=config)
    with pytest.raises(RecipeError, match=error) as raised:
        normalize_recipe(recipe_config, base_dir=tmp_path, registry=registry)
    assert any(e["path"].startswith(f"orchestrator.operators.{stage}") for e in raised.value.errors)
    assert not (tmp_path / "prepare.log").exists()
    assert not (tmp_path / "model.jsonl").exists()


@pytest.mark.usefixtures("configuration_checks")
def test_continuous_session_fragment_is_explicit_and_not_retry_safe(recipe_config, tmp_path):
    from tests.unit_tests.adapters.worker.continuous_session.session_inputs import recipe_with_continuous_session

    value = recipe_with_continuous_session(recipe_config, tmp_path)
    path = tmp_path / "recipe.yaml"
    path.write_text(yaml.safe_dump(value))
    resolved = load_recipe(path)
    binding = resolved.config["orchestrator"]["operators"]["optimize"]
    assert binding["module"] == "corsi.orchestration.operator.optimize.agentic_mutator"
    assert binding["name"] == "AgenticMutator"
    assert binding["config"]["session"]["backend"] == "jiuwenswarm"
    assert resolved.implementations["orchestrator.operators.optimize"]["retry_safe"] is False
    assert not (tmp_path / "conversation").exists()
    assert not (tmp_path / "prepare.log").exists()
    assert not (tmp_path / "model.jsonl").exists()

    registry = builtin_registry()
    entry = registry.resolve("optimize", "agentic_mutator")
    assert entry.module == "corsi.orchestration.operator.optimize.agentic_mutator"
    assert entry.implementation == "AgenticMutator"
    with pytest.raises(ValueError):
        registry.resolve("optimize", "continuous_session_mutator")


@pytest.mark.usefixtures("configuration_checks")
def test_session_opt_in_requires_optimize_scope_interface(recipe_config, tmp_path):
    original = normalize_recipe(recipe_config, base_dir=tmp_path)
    binding = recipe_config["orchestrator"]["operators"]["optimize"]
    binding.setdefault("config", {})["session"] = {"enabled": False}
    assert normalize_recipe(recipe_config, base_dir=tmp_path).config == original.config
    binding["config"]["session"]["enabled"] = True
    with pytest.raises(RecipeError, match="Operator must implement session_scope"):
        normalize_recipe(recipe_config, base_dir=tmp_path)
