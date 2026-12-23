# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Resource scope and the public snapshot bridge at the subprocess boundary."""

import sys

import pytest
import yaml

from corsi.application.evolution import _resolve_scope
from corsi.application.experiment import ExperimentError, load_experiment, plan_experiment
from corsi.application.harness import _recipe
from corsi.contracts.models import FileAccess, ScopeSpec
from corsi.harness.components import backend_rules, component_for
from corsi.harness.registry import harness
from corsi.substrate.storage.scope_guard import ScopeGuard
from tests.support.paths import PROJECT
from tests.unit_tests.run.experiment_profiles import write_experiment_profile


@pytest.mark.parametrize(("blocked", "expected"), [(False, FileAccess.READONLY), (True, FileAccess.NO_ACCESS)])
def test_wallace_host_scope_exposes_liteagent_manifest_read_only(blocked, expected):
    policy = dict(
        strategy="wallace",
        editable=["prompt"],
        readonly=[],
        modules={},
        no_access=["agent.yaml"] if blocked else [],
    )
    compiled, _, _ = _resolve_scope(
        dict(target=dict(resources="resources")),
        policy,
        {"prompt": ["prompts/**"]},
        lambda editable, readonly, fixed: dict(editable=editable, readonly=readonly, no_access=fixed),
        backend="liteagent",
    )
    guard = ScopeGuard(ScopeSpec(compiled["editable"], compiled["readonly"], compiled["no_access"]))
    assert guard.resolve("agent.yaml") == expected
    assert guard.resolve("prompts/system.md") == FileAccess.EDITABLE


def test_wallace_full_scope_keeps_runtime_and_builtin_tools_locked():
    from corsi.harness.liteagent import resource_components, validate_components

    declarations = resource_components("resources-full")
    with pytest.raises(ValueError, match="exceeds LiteAgent"):
        validate_components({"code": ["runtime/**"]}, "resources-full")
    profile = dict(target=dict(resources="resources-full", runtime={"interactive_sandbox": True}))
    policy = dict(strategy="wallace", editable=list(declarations), readonly=[], modules={})
    compiled, _, _ = _resolve_scope(
        profile,
        policy,
        declarations,
        lambda editable, readonly, fixed: dict(editable=editable, readonly=readonly, no_access=fixed),
        backend="liteagent",
    )
    guard = ScopeGuard(ScopeSpec(compiled["editable"], compiled["readonly"], compiled["no_access"]))
    for path in ("agent.yaml", "prompts/system.md", "skills/example/SKILL.md", "tools/parse.py", "rails/limit.py"):
        assert guard.resolve(path) == FileAccess.EDITABLE
    for path in ("runtime/agent.py", "tools/shell.py", "rails/skills.py", "middleware/jev_gate.py"):
        assert guard.resolve(path) == FileAccess.NO_ACCESS


def test_full_interactive_profile_supports_standalone_test(tmp_path):
    sample = yaml.safe_load((PROJECT / "examples/automationbench/experiment.yaml").read_text())
    sample["target"]["resources"] = "resources-full"
    sample["evaluation"]["benchmark"]["config"]["automationbench_python"] = sys.executable
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump(sample))
    config = load_experiment(path)["config"]
    assert config["target"]["runtime"]["interactive_sandbox"] is True
    assert config["evaluation"]["benchmark"]["config"]["counts"] == {"train": 0, "val": 0, "test": 1}


def test_experiment_uses_selected_manifest_and_independent_worker(tmp_path):
    path = write_experiment_profile(tmp_path / "experiment.yaml", "searchqa-pilot")
    value = yaml.safe_load(path.read_text())
    value.update(
        target=dict(
            kind="agent",
            backend="jiuwenswarm",
            resources="resources",
            environment="runtime",
            components={"skill": ["skills/*/SKILL.md"], "prompt": ["prompts/system.md"]},
            system_prompt=value["target"]["system_prompt"],
            runtime=dict(prompt_profile="qa_skill_v1"),
        ),
        worker=dict(backend="liteagent", max_turns=1),
        scope=dict(editable=["skill"], readonly=["prompt"]),
    )
    value["orchestrator"]["operators"].update(
        diagnose=dict(use="raw_passthrough"),
        optimize=dict(module="corsi.orchestration.operator.optimize.resource_evolution", name="BoundedPatchOptimize"),
    )
    path.write_text(yaml.safe_dump(value))
    config = load_experiment(path)["config"]
    target = config["target"]
    profile = dict(
        config,
        runtime=target["runtime"],
        worker=config["worker"],
        resources=target["resources"],
        components=target["components"],
    )
    selected = harness("jiuwenswarm")
    native = dict(source_dir=str(tmp_path), python_executable=sys.executable)
    recipe = _recipe("jiuwenswarm", selected, native, profile, {})
    assert recipe["target"]["adapter"]["module"] == "corsi.adapters.target.local"
    assert recipe["target"]["adapter"]["name"] == "LocalTarget"
    assert recipe["worker"]["client"]["config"]["backend"] == "liteagent"
    assert "source_dir" not in recipe["worker"]["client"]["config"]

    def scope(recipe):
        spec = recipe["scope"]
        return ScopeGuard(ScopeSpec(spec["editable"], spec["readonly"], spec["no_access"]))

    assert scope(recipe).resolve("skills/strict_output/SKILL.md") == "editable"
    assert scope(recipe).resolve("skills/strict_output/run.py") == "hidden"
    assert scope(recipe).resolve("skills/nested/strict_output/SKILL.md") == "hidden"
    assert scope(recipe).resolve("prompts/system.md") == "readonly"
    value["target"]["components"] = {"prompt": ["agent.yaml"], "skill": ["skills/*/SKILL.md"]}
    path.write_text(yaml.safe_dump(value))
    with pytest.raises(ValueError, match=r"agent.yaml"):
        load_experiment(path)
    value["target"]["components"] = {"skill": ["skills/*/SKILL.md"], "prompt": ["prompts/system.md"]}
    value["scope"]["modules"] = {"one": ["skills/strict_output/SKILL.md"]}
    path.write_text(yaml.safe_dump(value))
    config = load_experiment(path)["config"]
    profile["scope"] = config["scope"]
    narrowed = scope(_recipe("jiuwenswarm", selected, native, profile, {}))
    assert narrowed.resolve("skills/strict_output/SKILL.md") == "editable"
    assert narrowed.resolve("skills/another/SKILL.md") == "hidden"
    assert component_for("skills/another/SKILL.md", backend_rules(selected)) == "skill"


@pytest.mark.parametrize(
    ("category", "resource", "accepted"),
    [
        ("skill", "skills/strict_output/SKILL.md", True),
        ("skill", "prompts/system.md", False),
    ],
)
def test_experiment_plan_checks_paths_within_registered_category(tmp_path, monkeypatch, category, resource, accepted):
    from corsi.harness.jiuwenswarm import environment

    monkeypatch.setattr(
        environment,
        "load_environment",
        lambda _: {
            "backend": "jiuwenswarm",
            "source_dir": str(tmp_path),
            "python_executable": sys.executable,
        },
    )
    config = tmp_path / "experiment.yaml"
    from corsi.application.experiment import _merge
    from tests.unit_tests.run.experiment_configurations import configuration

    template = configuration(
        benchmark="searchqa",
        method="component",
        harness="jiuwenswarm",
        overrides={"scope": {"editable": ["prompt"], "readonly": ["skill", "config"], "modules": {}}},
    )
    value = _merge(
        template,
        dict(
            target=dict(
                resources="resources",
                runtime=dict(prompt_profile="qa_skill_v1", allowed_tools=["read_file"]),
                components={category: [resource]},
            ),
            orchestrator=dict(
                operators=dict(filter=dict(use="resource_guard", config=dict(required_entries={resource: True})))
            ),
            scope=dict(editable=[category], readonly=[], modules={}),
        ),
    )
    config.write_text(yaml.safe_dump(value))
    destination = tmp_path / "prepared"
    if accepted:
        plan = plan_experiment(config, destination)
        assert plan["recipe"]["scope"]["editable"] == [resource]
    else:
        with pytest.raises(ExperimentError, match=f"Resource {category}: {resource}"):
            plan_experiment(config, destination)
    assert not destination.exists()


def test_builtin_hello_world_uses_the_public_jiuwenswarm_contract(tmp_path):
    from corsi.application.recipe.scope import query_experiment_scope

    cfg = tmp_path / "jiuwen-hello.yaml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "name": "jiuwenswarm-hello-world",
                "target": {
                    "kind": "agent",
                    "backend": "jiuwenswarm",
                    "environment": "/opt/corsi-backends/jiuwenswarm",
                    "system_prompt": "Follow the user's requested output format exactly.",
                },
                "orchestrator": {"use": "evaluation", "operators": {}},
                "loop": {"max_attempts": 0, "run_seed": 42},
                "evaluation": {
                    "benchmark": {"use": "hello_world", "config": {"seed": 42, "counts": {"test": 1}}}
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    config = load_experiment(cfg)["config"]
    assert config["target"]["backend"] == "jiuwenswarm"
    assert config["target"]["system_prompt"].strip()
    assert config["evaluation"]["benchmark"]["config"]["counts"] == dict(train=0, val=0, test=1)
    result = query_experiment_scope(
        config,
        {"ahe": {"orchestrator": {"use": "ahe"}}},
        method="ahe",
    )
    assert result["selection"]["kind"] == "frozen"
    assert result["selection"]["frozen_reason"] == "initial"
    assert result["methods"]["ahe"] == dict(available=False, reason="该模板只评估冻结资源")
