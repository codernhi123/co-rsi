# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline recipe contract test for the single-GPU 4B JEV subset smoke script."""

from __future__ import annotations

from corsi.kernel.recipe import normalize_recipe
from tests.acceptance.jev_4b_smoke.run_subset_kernel_loop import build_subset_recipe


def test_build_subset_recipe_reuses_public_4b_template(tmp_path) -> None:
    ds_dir = tmp_path / "datasets"
    dev_manifest = ds_dir / "jev_dev_manifest.jsonl"
    recipe_dict = build_subset_recipe(
        ds_dir=ds_dir,
        dev_manifest=dev_manifest,
        hjb_root=tmp_path / "hjb",
        djb_root=tmp_path / "djb",
        max_attempts=3,
        max_samples_per_round=480,
    )
    assert "schema_version" not in recipe_dict
    assert "kind" not in recipe_dict["target"]
    assert "worker" not in recipe_dict
    assert recipe_dict["target"]["adapter"]["name"] == "JevBatchServingTarget"
    assert recipe_dict["trainer"]["config"]["data_pool_dir"] == str(ds_dir)
    assert recipe_dict["trainer"]["config"]["devices"] == [0]
    assert recipe_dict["loop"]["max_attempts"] == 3
    resolved = normalize_recipe(recipe_dict, base_dir=tmp_path, components=False)
    assert resolved.config["name"] == "corsi-jev-4b-subset-validation"
