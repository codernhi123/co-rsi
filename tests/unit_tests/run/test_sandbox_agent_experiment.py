# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Experiment assembly of operator-owned sandbox commands."""

import json
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from corsi.adapters.benchmark.registry import BENCHMARKS
from corsi.application.experiment import ExperimentError, load_experiment, plan_experiment, prepare_validated_experiment
from corsi.kernel.recipe import normalize_recipe
from corsi.report import comparison, publication
from tests.unit_tests.reports.pair_conditions import commit_preparation


@pytest.fixture
def sandbox_document(monkeypatch, tmp_path):
    entry = replace(BENCHMARKS["harbor"], task_kind="sandbox_artifacts")
    monkeypatch.setitem(BENCHMARKS, "sandbox_fixture", entry)
    return {
        "name": "sandbox-smoke",
        "target": {
            "kind": "agent",
            "backend": "sandbox_agent",
            "runtime": {
                "agent_argv": ["sh", "-c", "cat prompts/system.md instruction.md"],
                "handoff_mode": "snapshot",
            },
        },
        "evaluation": {
            "benchmark": {
                "use": "sandbox_fixture",
                "config": {"path": str(tmp_path), "counts": {"train": 2, "val": 1, "test": 1}},
            },
        },
    }


@pytest.mark.usefixtures("configuration_checks")
@pytest.mark.parametrize("evolve", [False, True])
def test_prepare_sandbox_agent(tmp_path, sandbox_document, evolve):
    if evolve:
        sandbox_document.update(
            worker={"backend": "liteagent"},
            scope={"editable": ["prompt"]},
            orchestrator={"preset": "gepa"},
            loop={"max_attempts": 1},
        )
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump(sandbox_document), encoding="utf-8")
    root = tmp_path / "input"

    plan = plan_experiment(path, root, operation="run" if evolve else "evaluate")
    plan["checked_recipe"] = normalize_recipe(plan["recipe"], base_dir=plan["base_dir"])
    prepare_validated_experiment(plan, root, offline=True)
    recipe = yaml.safe_load((root / "recipe.yaml").read_bytes())
    target = recipe["target"]["adapter"]
    assert target["name"] == "SandboxAgentTarget"
    assert target["module"] == "corsi.adapters.target.sandbox_agent"
    config = target["config"]
    assert config["agent_argv"] == sandbox_document["target"]["runtime"]["agent_argv"]
    assert config["handoff_mode"] == "snapshot"
    assert not {"backend", "max_tokens", "model_api", "source_dir"}.intersection(config)
    assert (root / "source/prompts/system.md").read_bytes().strip()
    if evolve:
        assert recipe["worker"]["client"]["config"]["backend"] == "liteagent"
        assert recipe["scope"]["editable"] == ["prompts/system.md"]
        assert recipe["loop"]["max_attempts"] == 1
    else:
        assert recipe.get("worker") is None
        assert recipe["loop"]["max_attempts"] == 0


@pytest.mark.parametrize(
    "runtime, error",
    [
        ({}, "agent_argv"),
        ({"agent_argv": []}, "agent_argv"),
        ({"agent_argv": ["sh"], "handoff_mode": "bad"}, "handoff_mode"),
    ],
)
def test_invalid_command_rejected_at_load(tmp_path, sandbox_document, runtime, error):
    sandbox_document["target"]["runtime"] = runtime
    with pytest.raises(ExperimentError, match=error):
        load_experiment(tmp_path / "experiment.yaml", content=yaml.safe_dump(sandbox_document).encode())


def _prepare_comparison_run(tmp_path, mode, operation):
    examples = Path(__file__).resolve().parents[3] / "examples/workbuddy_office/jiuwenswarm"
    root = tmp_path / mode
    plan = plan_experiment(examples / f"{mode}.yaml", root / "input", operation=operation)
    target = plan["recipe"]["target"]
    runtime = target["adapter"]["config"]
    assert runtime["agent_argv"] == ["/opt/jiuwenswarm/run-sandbox"]
    assert runtime["timeout"] == 600
    assert runtime["allowed_domains"] == []
    metadata = dict(schema_version=1, layout=publication.LAYOUT, operation=operation, experiment=plan["resolved"])
    (root / "reports").mkdir(parents=True)
    (root / "reports/experiment.json").write_text(json.dumps(metadata), encoding="utf-8")
    (root / "input/source/prompts").mkdir(parents=True)
    (root / "input/source/prompts/system.md").write_bytes(b"initial")
    (root / "input/recipe.yaml").write_text(yaml.safe_dump(plan["recipe"]), encoding="utf-8")
    commit_preparation(root, {"test": 1})


@pytest.mark.usefixtures("configuration_checks")
def test_jiuwenswarm_office_examples_pair_after_loading(tmp_path):
    _prepare_comparison_run(tmp_path, "baseline", "evaluate")
    _prepare_comparison_run(tmp_path, "gepa", "run")
    configs, _, _ = comparison.check_inputs(tmp_path / "baseline", tmp_path / "gepa")
    assert configs[0]["evaluation"]["recovery"] == configs[1]["evaluation"]["recovery"]
