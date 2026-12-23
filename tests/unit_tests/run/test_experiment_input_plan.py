# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Experiment input declarations before preparation."""

import pytest

from corsi.application.doctor import failed, input_resource_checks
from corsi.application.experiment import plan_experiment
from corsi.kernel.recipe import normalize_recipe
from tests.support.paths import PROJECT


@pytest.mark.usefixtures("local_component_checks")
def test_experiment_plan_defers_only_generated_paths(tmp_path):
    plan = plan_experiment(PROJECT / "examples/searchqa/recipe.yaml", tmp_path / "input", operation="evaluate")
    resolved = normalize_recipe(plan["recipe"], base_dir=plan["base_dir"])
    before = input_resource_checks(resolved.config, resolved.input_resources, generated=plan["generated_resources"])
    assert not failed(before)
    benchmark = next(c for c in before if c["evidence"].get("component") == "evaluation.benchmark")
    assert benchmark["status"] == "skip"
    assert benchmark["evidence"]["deferred"] == ["evaluation.benchmark.config.manifest"]
    assert failed(input_resource_checks(resolved.config, resolved.input_resources))
    assert not (tmp_path / "input").exists()
