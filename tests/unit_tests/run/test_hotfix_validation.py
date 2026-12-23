# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Patch boundaries use the same normalized Recipe contract as submission."""

import copy

import pytest

from corsi.application.hotfix import _validate
from corsi.kernel.recipe import normalize_recipe


@pytest.mark.usefixtures("configuration_checks")
@pytest.mark.parametrize(
    "patch,reason",
    [
        ({"loop": {"budget": {"currency": "USD"}}}, "pricing"),
        ({"orchestrator": {"operators": {"new_role": {}}}}, "add or remove"),
    ],
)
def test_invalid_patch_is_rejected(recipe_config, tmp_path, patch, reason):
    config = normalize_recipe(recipe_config, base_dir=tmp_path).config
    with pytest.raises(ValueError, match=reason):
        _validate(copy.deepcopy(config), {}, patch, tmp_path)


@pytest.mark.usefixtures("configuration_checks")
def test_fixed_stage_cannot_be_silently_replaced(recipe_config, tmp_path):
    config = normalize_recipe(recipe_config, base_dir=tmp_path).config
    # AHE owns Gate; reject it before re-normalization can restore the fixed binding.
    config["orchestrator"]["use"] = "ahe"
    with pytest.raises(ValueError, match="fixed"):
        _validate(config, {}, {"orchestrator": {"operators": {"gate": {"use": "simple_hillclimb_gate"}}}}, tmp_path)
