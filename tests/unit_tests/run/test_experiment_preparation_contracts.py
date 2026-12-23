# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated experiment preparation, frozen resume, and packaged harness delivery contracts."""

import json
import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from corsi.application.experiment import load_experiment
from corsi.application.experiment_run import execute
from corsi.application.recipe.scope import query_experiment_scope
from corsi.harness.registry import HARNESSES
from tests.support.liteagent_search import offline_scene as offline_scene
from tests.support.prompt_method import write_prompt_method_config
from tests.unit_tests.harness.smoke_recipe import prepare
from tests.unit_tests.run.experiment_configurations import configuration, entry, write_single_config
from tests.unit_tests.run.experiment_fixture_materialization import write_fixture


@pytest.mark.usefixtures("local_component_checks")
def test_prepare_and_resume_use_frozen_flat_config_without_original_yaml(tmp_path, monkeypatch):
    from tests.support.synthetic_dataset import install_synthetic_dataset, set_offline_models

    monkeypatch.setitem(
        HARNESSES,
        "liteagent",
        replace(HARNESSES["liteagent"], target="tests.unit_tests.harness.liteagent.local_execution:LocalMethodTarget"),
    )
    install_synthetic_dataset(monkeypatch, "searchqa")
    set_offline_models(monkeypatch)
    config = entry(method="gepa", dataset="sampled")
    config["overrides"] = {"evaluation": {"benchmark": {"config": {"counts": {"train": 2, "val": 1, "test": 1}}}}}
    # An external checkout can be removed after prepare. Keep source checkout fixtures intact.
    for role in ("dataset", "method"):
        source = Path(config[role])
        fragment = tmp_path / (role + ".yaml")
        shutil.copyfile(source, fragment)
        config[role] = fragment.name
    selected = tmp_path / "selected.yaml"
    selected.write_text(yaml.safe_dump(config), encoding="utf-8")
    standalone = tmp_path / "experiment.yaml"
    write_fixture(selected, standalone)
    for path in (selected, tmp_path / "dataset.yaml", tmp_path / "method.yaml"):
        path.unlink()
    output = tmp_path / "prepared"
    prepared, code = execute(output, config=standalone, prepare_only=True, offline=True)
    assert code == 0 and prepared["model_calls"] == 0
    metadata = json.loads((output / "reports/experiment.json").read_text())
    assert "schema_version" not in metadata["experiment"]["config"]
    assert metadata["experiment"]["config"]["orchestrator"]["use"] == "population"
    assert "schema_version" not in yaml.safe_load((output / "reports/experiment.yaml").read_text())
    recipe = (output / "input/recipe.yaml").read_bytes()
    members = {
        split: (output / "input/dataset" / (split + ".jsonl")).read_bytes() for split in ("train", "val", "test")
    }
    standalone.unlink()
    restored, code = execute(output, resume=True, prepare_only=True, offline=True)
    assert code == 0 and restored["model_calls"] == 0
    assert (output / "input/recipe.yaml").read_bytes() == recipe
    assert json.loads((output / "reports/experiment.json").read_text()) == metadata
    assert all(
        (output / "input/dataset" / (split + ".jsonl")).read_bytes() == value for split, value in members.items()
    )
    assert not (output / "logs/run.log").exists()
    text = (output / "README.md").read_text()
    assert "GEPA" in text or "gepa" in text
    with pytest.raises(ValueError, match="requires corsi run"):
        execute(output, resume=True, evaluate_only=True)


@pytest.mark.parametrize(
    "method,benchmark",
    [("gepa", "hotpotqa")],
)
@pytest.mark.usefixtures("configuration_checks")
def test_prepare_freezes_method_operators_and_instruction_path(tmp_path, monkeypatch, offline_scene, method, benchmark):
    config = write_prompt_method_config(tmp_path, monkeypatch, method, benchmark)
    root = tmp_path / "experiment"
    prepared, code = execute(root, config=config, offline=True, prepare_only=True)
    assert code == 0 and prepared["model_calls"] == 0
    frozen = yaml.safe_load((root / "input/recipe.yaml").read_text())
    flow = frozen["orchestrator"]
    assert flow["use"] == {"gepa": "population", "ace": "ace", "opro": "opro"}[method]
    assert frozen["scope"]["editable"] == ["prompts/alternate.md"]
    assert (root / "input/source/prompts/alternate.md").is_file()
    assert not (root / "input/source/prompts/system.md").exists()
    assert not (root / "run/archive.jsonl").exists()
    assert frozen["worker"]["client"]["config"]["upstream_stream"] is True
    receipt = json.loads((root / "reports/experiment.json").read_text())
    assert receipt["experiment"]["config"]["evaluation"]["benchmark"]["use"] == benchmark
    for stage in ("diagnose", "optimize"):
        options = flow["operators"][stage]["config"]
        if method == "opro":
            assert "optimization_object" not in options
        else:
            assert options["optimization_object"]["paths"] == ["prompts/alternate.md"]
    if method == "gepa":
        assert flow["config"]["max_metric_calls"] == 7
        assert flow["config"]["reflection_minibatch_size"] == 2
    elif method == "ace":
        preview = query_experiment_scope(load_experiment(config)["config"], {})["selection"]
        updater = flow["operators"]["optimize"]
        assert preview["operators"]["optimize"] == updater
        assert updater["name"] == "ACEPlaybookUpdater"
        assert flow["config"]["batch_size"] == 2
        assert flow["config"]["max_reflection_rounds"] == 3
        assert flow["config"]["eval_steps"] == 1
    else:
        assert flow["config"]["candidate_count"] == 2
        assert flow["operators"]["diagnose"]["name"] == "OPROHistoryDiagnoser"
        assert "score" not in flow["operators"]
        assert frozen["loop"]["max_attempts"] == 1


@pytest.mark.usefixtures("configuration_checks")
def test_zero_attempt_gepa_prepare_freezes_evaluation_only(
    tmp_path,
    monkeypatch,
    offline_scene,
):
    from corsi.application import harness

    def unexpected_worker(*args, **kwargs):
        pytest.fail("Evaluation-only Recipe tried to select a Worker")

    monkeypatch.setattr(harness, "worker_selection", unexpected_worker)
    document = configuration(
        method="gepa",
        mode="baseline",
        dataset="sampled",
        overrides={
            "evaluation": {"benchmark": {"config": {"counts": {"train": 1, "val": 1, "test": 1}}}},
        },
    )
    document["worker"] = {"backend": "absent-worker"}
    path = tmp_path / "evaluation.yaml"
    write_single_config(path, document)
    root = tmp_path / "evaluation"
    prepared, code = execute(root, config=path, offline=True, prepare_only=True)
    assert code == 0 and prepared["model_calls"] == 0
    frozen = yaml.safe_load((root / "input/recipe.yaml").read_text())
    assert not (root / "run").exists()
    assert frozen["worker"] is None and frozen["orchestrator"]["operators"] == {}
    assert frozen["orchestrator"]["use"] == "evaluation"


class AgentDeliveryTests(unittest.TestCase):
    def test_prepare_writes_relative_inputs_and_does_not_open_test(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "prepared"
            prepare(output)
            recipe = yaml.safe_load((output / "recipe.yaml").read_text())
            benchmark = recipe["evaluation"]["benchmark"]["config"]
            self.assertEqual(benchmark, dict(train="tasks/train.jsonl", val="tasks/val.jsonl"))
            self.assertEqual(
                sorted(path.name for path in (output / "tasks").iterdir()),
                ["train.jsonl", "val.jsonl"],
            )
            self.assertTrue((output / "source/runtime/agent.py").is_file())
            with self.assertRaises(FileExistsError):
                prepare(output)
