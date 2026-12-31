# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Resource scope and the public snapshot bridge at the subprocess boundary."""

import sys

import pytest
import yaml

from corsi.application.experiment import ExperimentError, load_experiment, plan_experiment
from corsi.application.harness import _recipe
from corsi.contracts.models import ScopeSpec
from corsi.harness.components import backend_rules, component_for
from corsi.harness.registry import harness
from corsi.substrate.storage.scope_guard import ScopeGuard
from tests.unit_tests.run.experiment_profiles import write_experiment_profile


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


@pytest.mark.parametrize("execution", ["process", "acp", None])
def test_selected_jiuwenswarm_environment_is_bound_once_for_both_roles(tmp_path, monkeypatch, execution):
    from corsi.adapters.worker.client import AgentClient
    from tests.support.paths import PROJECT

    template = PROJECT / "examples/swebench/jiuwenswarm-component-smoke.yaml"
    if execution != "process":
        config = yaml.safe_load(template.read_text())
        if execution:
            config["worker"]["execution"] = execution
        else:
            config["worker"].pop("execution")
        template = tmp_path / "template.yaml"
        template.write_text(yaml.safe_dump(config))
    original = load_experiment(template)
    plans = []
    # Compare fingerprints after switching runtime directories.
    for name in ("first", "second"):  # test-lint: allow-loop
        binaries = tmp_path / name / "bin"
        binaries.mkdir(parents=True)
        (binaries.parent / "pyvenv.cfg").touch()
        for command in ("python", "jiuwenswarm-app", "jiuwenswarm-acp"):
            (binaries / command).touch(mode=0o755)
        monkeypatch.setenv("CORSI_JIUWENSWARM_BIN_DIR", str(binaries))
        assert load_experiment(template) == original
        plan = plan_experiment(template, tmp_path / "out")
        plans.append(plan)
        assert plan["resolved"]["config"]["target"]["environment"] == str(binaries.parent)
        for role in (plan["recipe"]["target"]["adapter"], plan["recipe"]["worker"]["client"]):
            assert role["config"]["python_executable"] == str(binaries / "python")
    assert plans[0]["resolved"]["sha256"] != plans[1]["resolved"]["sha256"]
    separate = yaml.safe_load(template.read_text())
    separate["worker"]["environment"] = str(tmp_path / "first")
    path = tmp_path / "separate.yaml"
    path.write_text(yaml.safe_dump(separate))
    recipe = plan_experiment(path, tmp_path / "out")["recipe"]
    assert recipe["target"]["adapter"]["config"]["python_executable"] == str(binaries / "python")
    worker = AgentClient.normalize_config(recipe["worker"]["client"]["config"], base_dir=tmp_path)
    assert worker["python_executable"] == str(tmp_path / "first/bin/python")
    (binaries / "jiuwenswarm-acp").unlink()
    with pytest.raises(ValueError, match="jiuwenswarm-acp"):
        plan_experiment(template, tmp_path / "out")
    restored = plan_experiment(template, tmp_path / "out", frozen=plans[0]["resolved"])
    assert restored["recipe"] == plans[0]["recipe"]
    explicit = yaml.safe_load(template.read_text())
    explicit["target"]["environment"] = str(tmp_path / "first")
    path = tmp_path / "explicit.yaml"
    path.write_text(yaml.safe_dump(explicit))
    assert plan_experiment(path, tmp_path / "out")["resolved"]["sha256"] == plans[0]["resolved"]["sha256"]
