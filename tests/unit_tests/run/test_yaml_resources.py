# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Trusted YAML declarations and candidate resource boundaries."""

import pytest
import yaml

from corsi.application.evolution import compile_policy
from corsi.application.experiment import _merge, load_experiment
from corsi.contracts.models import ScopeSpec
from corsi.harness.components import rules, validate_agent
from corsi.substrate.storage.scope_guard import ScopeGuard
from tests.support.paths import PROJECT

EXPERIMENT = PROJECT / "tests/fixtures/evolution/resources.yaml"


def test_yaml_components_modules_freeze_and_permissions(tmp_path):
    resolved = load_experiment(EXPERIMENT)
    config = resolved["config"]
    assert "components_file" not in config["target"]
    assert config["target"]["components"]["tool"] == ["tools/**"]
    assert any(row["path"].endswith("components.yaml") for row in resolved["sources"])
    scope, operators = compile_policy(
        config,
        ["runtime/**", "tools/**", "agent.yaml", "components.yaml"],
        config["target"]["components"],
    )
    guard = ScopeGuard(ScopeSpec(scope["editable"], scope["readonly"], scope["no_access"]))
    assert guard.resolve("runtime/agent.py") == "editable"
    assert guard.resolve("tools/shell.py") == "editable"
    assert guard.resolve("agent.yaml") == "editable"
    assert guard.resolve("skills/main/SKILL.md") == "editable"
    assert guard.resolve("components.yaml") == "no_access"
    assert guard.resolve("runtime/llm.py") == "hidden"  # Modules narrow the full code component.
    assert guard.resolve("tools/new.py") == "hidden"
    operators = config["orchestrator"]["operators"]
    assert operators["filter"].get("name") == "ResourceGuard" or operators["filter"].get("use") == "resource_guard"
    frozen = tmp_path / "frozen.yaml"
    frozen.write_text(yaml.safe_dump(config))
    assert load_experiment(frozen)["sha256"] == resolved["sha256"]


@pytest.mark.parametrize("value", [{"code": ["../outside"]}])
def test_invalid_declarations(value):
    with pytest.raises(ValueError):
        rules(value)


@pytest.mark.parametrize("config", [{"llm": {"model": "other"}}])
def test_trusted_controls_cannot_enter_agent_config(config):
    with pytest.raises(ValueError):
        validate_agent(yaml.safe_dump(config))


@pytest.mark.parametrize(
    "override",
    [
        {"target": {"runtime": {"trusted_model_gateway": False}}},
        {"scope": {"modules": {"bad": ["components.yaml"]}}},
    ],
)
def test_unsafe_execution_rejected_at_yaml_entry(tmp_path, override):
    base = load_experiment(EXPERIMENT)["config"]
    config = tmp_path / "bad.yaml"
    config.write_text(yaml.safe_dump(_merge(base, override)))
    with pytest.raises(ValueError):
        load_experiment(config)


def test_yaml_component_file_can_narrow_registered_paths(tmp_path):
    declarations = tmp_path / "components.yaml"
    declarations.write_text("code: [rails/**, sub_agents/**]\nskill: [skills/**]\n")
    config = load_experiment(EXPERIMENT)["config"]
    config["target"].pop("components")
    config["target"]["components_file"] = "components.yaml"
    config["scope"].update(editable=["code"], readonly=["skill"], modules={})
    config["orchestrator"]["operators"]["filter"] = {"use": "resource_guard"}
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump(config))
    value = load_experiment(path)["config"]
    scope, _ = compile_policy(value, ["components.yaml"], value["target"]["components"])
    guard = ScopeGuard(ScopeSpec(scope["editable"], scope["readonly"], scope["no_access"]))
    assert guard.resolve("rails/new.py") == "editable"
    assert guard.resolve("sub_agents/new.md") == "editable"
    assert guard.resolve("skills/main/SKILL.md") == "readonly"
    assert guard.resolve("tools/shell.py") == "hidden"
    assert guard.resolve("runtime/agent.py") == "hidden"


def test_custom_component_name_cannot_bypass_external_metering():
    config = load_experiment(EXPERIMENT)["config"]
    config["target"]["runtime"]["trusted_model_gateway"] = False
    config["scope"].update(editable=["prompt"], readonly=[], modules={})
    with pytest.raises(ValueError, match="trusted_model_gateway"):
        compile_policy(config, [], {"prompt": ["rails/**"]})
