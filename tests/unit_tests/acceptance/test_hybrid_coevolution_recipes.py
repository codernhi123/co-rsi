# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Hybrid co-evolution acceptance workspace recipe contracts."""

from __future__ import annotations

import json

import yaml

from tests.acceptance.hybrid_coevolution.prepare_hybrid_workspace import build_recipes


def test_prepare_hybrid_workspace_isolates_group_blob_stores(tmp_path) -> None:
    ds_dir = tmp_path / "ds"
    ds_dir.mkdir()
    for split in ("train", "val", "test"):
        (ds_dir / f"{split}.jsonl").write_text('{"task_id":"t1"}\n', encoding="utf-8")
    manifest = ds_dir / "manifest.json"
    manifest.write_text("{}", encoding="utf-8")
    pool_dir = tmp_path / "pool"
    pool_dir.mkdir()
    seed_dir = tmp_path / "work" / "workspace_seed"
    seed_dir.mkdir(parents=True)

    recipes = build_recipes(
        tmp_path / "work",
        benchmark_name="bfcl_v3_multi_turn",
        primary_manifest=manifest,
        ood_manifest=None,
        pool_dir=pool_dir,
        jev_backend="portable_jev",
        trainer_engine="portable_jev",
        use_mock_benchmark=True,
        strategy="p2",
    )
    meta = json.loads((tmp_path / "work" / "ablation_manifest.json").read_text(encoding="utf-8"))
    stores = meta["blob_stores"]
    assert stores.keys() == recipes.keys()
    assert len(set(stores.values())) == len(recipes)
    for group, recipe in recipes.items():
        cfg = yaml.safe_load(recipe.read_bytes())
        assert "schema_version" not in cfg
        assert "kind" not in cfg["target"]
        assert cfg["target"]["adapter"]["config"]["blob_store_dir"] == stores[group]
        if "trainer" in cfg:
            assert cfg["trainer"]["config"]["blob_store_dir"] == stores[group]
        if group == "G3":
            filter_cfg = cfg["orchestrator"]["config"]["stages"][0]["operators"]["filter"]["config"]
            assert filter_cfg["require_all_hooks_enabled"] is True
