# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Experiment selection, composition, and configurable stage boundaries."""

import pytest
import yaml

from corsi.application.experiment import load_experiment
from tests.unit_tests.run.experiment_configurations import compose_descriptor, entry, write_config


@pytest.mark.parametrize(
    "override",
    [
        dict(training=dict(num_epochs=1, batch_size=7)),
        dict(orchestrator=dict(config=dict(unknown_parameter=1))),
        dict(scope=dict(editable=["code"])),
    ],
)
def test_conflicting_schedule_unknown_parameters_and_resource_scope_rejected(tmp_path, override):
    config = tmp_path / "invalid.yaml"
    base = compose_descriptor(entry(method="gepa"))
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            base[key] = {**base[key], **value}
        else:
            base[key] = value
    config.write_text(yaml.safe_dump(base))
    with pytest.raises(ValueError):
        load_experiment(config)


@pytest.mark.parametrize("method,stage", [("ahe", "gate")])
def test_experiment_rejects_explicit_unused_or_fixed_stage(tmp_path, method, stage):
    path = tmp_path / "method.yaml"
    descriptor = entry(method=method)
    descriptor["overrides"] = {"orchestrator": {"operators": {stage: {"use": "simple_hillclimb_gate"}}}}
    path.write_text(yaml.safe_dump(compose_descriptor(descriptor)))
    with pytest.raises(ValueError, match=rf"orchestrator.operators.{stage}"):
        load_experiment(path)


def test_native_method_discards_inherited_default_stages_but_checks_local_ones(tmp_path):
    native = write_config(tmp_path / "native.yaml", method="ace")
    assert set(load_experiment(native)["config"]["orchestrator"]["operators"]) == {
        "rollout",
        "diagnose",
        "optimize",
        "filter",
    }
    doc = yaml.safe_load(native.read_text())
    doc["orchestrator"]["operators"]["select"] = {"use": "greedy_best"}
    native.write_text(yaml.safe_dump(doc))
    with pytest.raises(ValueError, match="orchestrator.operators.select"):
        load_experiment(native)


def test_jiuwen_and_current_liteagent_method_assembly_coexist(tmp_path, monkeypatch):
    from corsi.application.experiment import plan_experiment

    metadata = dict(
        backend="jiuwenswarm",
        source_dir=str(tmp_path / "native/sources/jiuwenswarm"),
        python_executable=str(tmp_path / "native/venv/bin/python"),
    )
    monkeypatch.setattr("corsi.harness.jiuwenswarm.environment.load_environment", lambda directory: metadata)
    for method, benchmark, flow in (
        ("component", "hotpotqa", "default"),
        ("opro", "searchqa", "opro"),
        ("ahe", "searchqa", "ahe"),
    ):
        jiuwen = plan_experiment(
            write_config(
                tmp_path / ("jiuwen-" + method + ".yaml"),
                method=method,
                benchmark=benchmark,
                harness="jiuwenswarm",
                dataset="sampled",
            ),
            tmp_path / ("jiuwen-" + method),
        )["recipe"]
        assert jiuwen["orchestrator"]["use"] == flow
        target, worker = jiuwen["target"]["adapter"], jiuwen["worker"]["client"]
        assert target["name"] == "LocalTarget" and target["config"]["backend"] == "jiuwenswarm"
        assert (worker["module"], worker["name"]) == (
            "corsi.adapters.worker.client",
            "AgentClient",
        )
        if method == "component":
            assert jiuwen["scope"] == dict(
                editable=["agent.yaml", "prompts/system.md", "skills/strict_output/SKILL.md"],
                readonly=[],
                no_access=["config/**", "components.yaml"],
            )

    image = "liteagent-test:explicit"
    for method, flow in (("component", "default"), ("ace", "ace"), ("opro", "opro"), ("ahe", "ahe")):
        mini = plan_experiment(
            write_config(
                tmp_path / ("mini-" + method + ".yaml"),
                method=method,
                overrides=dict(agent=dict(target=dict(container_image=image), worker=dict(container_image=image))),
            ),
            tmp_path / ("mini-" + method),
        )["recipe"]
        assert mini["orchestrator"]["use"] == flow
        assert mini["target"]["adapter"]["config"]["container_image"] == image
        assert mini["worker"]["client"]["config"]["container_image"] == image
        assert mini["target"]["adapter"]["config"]["backend"] == "liteagent"
        assert mini["worker"]["client"]["config"]["backend"] == "liteagent"
