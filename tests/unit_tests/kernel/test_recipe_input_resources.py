# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Declared input preflight through real component workers and preparation."""

import pytest
import yaml

from corsi.kernel.recipe import load_recipe
from tests.support.recipe import make_config


def recipe(tmp_path, name, config):
    value = make_config(tmp_path)
    value["target"]["adapter"] = dict(module="tests.unit_tests.doctor.test_declared_inputs", name=name, config=config)
    path = tmp_path / "recipe.yaml"
    path.write_text(yaml.safe_dump(value))
    return path


def test_missing_declared_input_blocks_init_before_business_writes(tmp_path):
    from corsi.application.doctor import PreflightError
    from corsi.kernel.assembly import create_run

    path = recipe(tmp_path, "DeclaredTarget", dict(dataset_path="missing"))
    resolved = load_recipe(path, components=False)
    output = tmp_path / "run"
    with pytest.raises(PreflightError, match="input.resources"):
        with create_run(resolved, run_dir=output):
            pytest.fail("Missing resource reached assembly")
    assert not output.exists()
