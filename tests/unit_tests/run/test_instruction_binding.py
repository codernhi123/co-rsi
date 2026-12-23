# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bind a Target's instruction path through method configuration."""

from dataclasses import replace

import pytest

from corsi.application.evolution import compile_policy
from corsi.application.experiment import load_experiment
from corsi.harness.registry import HARNESSES, harness
from tests.unit_tests.run.experiment_configurations import write_config


@pytest.mark.parametrize("method", ["gepa"])
def test_target_instruction_declaration_drives_all_method_bindings(tmp_path, monkeypatch, method):
    monkeypatch.setitem(HARNESSES, "liteagent", replace(harness("liteagent"), instruction_file="prompts/custom.md"))
    path = tmp_path / "custom.yaml"
    write_config(
        path,
        method=method,
        overrides=dict(evolution=dict(modules=dict(instruction=["prompts/custom.md"]))),
    )
    config = load_experiment(path)["config"]
    scope, operators = compile_policy(
        config,
        harness("liteagent").no_access,
        config["target"]["components"],
        instruction_file=harness("liteagent").instruction_file,
    )
    assert scope["editable"] == ["prompts/custom.md"]
    for stage in ("diagnose", "optimize"):
        if method == "opro":
            assert "optimization_object" not in operators[stage]["config"]
        else:
            assert operators[stage]["config"]["optimization_object"]["paths"] == ["prompts/custom.md"]


@pytest.mark.parametrize("instruction", [None, "../escape.md"])
def test_invalid_target_instruction_is_rejected(tmp_path, monkeypatch, instruction):
    monkeypatch.setitem(HARNESSES, "liteagent", replace(harness("liteagent"), instruction_file=instruction))
    with pytest.raises(ValueError):
        load_experiment(write_config(tmp_path / "invalid.yaml", method="gepa"))


@pytest.mark.parametrize(
    "declared,message",
    [("prompts/alternate.md", "differs from the selected system prompt")],
)
def test_missing_or_unused_target_instruction_fails_during_offline_preparation(
    tmp_path, monkeypatch, declared, message
):
    from corsi.harness import liteagent

    seed = liteagent.materialize(tmp_path / "seed")
    (seed / "prompts/alternate.md").write_text("Unused instruction", encoding="utf-8")
    monkeypatch.setattr(liteagent, "RESOURCES", seed)
    monkeypatch.setitem(HARNESSES, "liteagent", replace(harness("liteagent"), instruction_file=declared))
    path = tmp_path / "missing.yaml"
    write_config(
        path,
        method="gepa",
        dataset="sampled",
        overrides=dict(evolution=dict(modules=dict(instruction=[declared]))),
    )
    from corsi.application.experiment_run import execute
    from tests.unit_tests.run.synthetic_benchmark_plan import (
        install_synthetic_benchmark,
        synthetic_source_plan,
    )

    install_synthetic_benchmark(monkeypatch)
    synthetic_source_plan(monkeypatch)
    import yaml

    from tests.unit_tests.run.experiment_configurations import write_single_config

    write_single_config(path, yaml.safe_load(path.read_text()))
    with pytest.raises(ValueError, match=message):
        execute(tmp_path / "experiment", config=path, offline=True, prepare_only=True)


def test_parameter_overrides_report_resource_conflict_at_the_field(tmp_path):
    import yaml

    from tests.unit_tests.run.experiment_configurations import compose_descriptor, entry

    override = dict(
        orchestrator=dict(
            operators=dict(
                optimize=dict(config=dict(optimization_object=dict(kind="instruction", paths=["prompts/other.md"])))
            )
        )
    )
    descriptor = entry(method="gepa")
    descriptor["overrides"] = override
    path = tmp_path / "conflict.yaml"
    path.write_text(yaml.safe_dump(compose_descriptor(descriptor)))
    with pytest.raises(ValueError, match=r"orchestrator\.operators\.optimize\.config\.optimization_object"):
        load_experiment(path)
