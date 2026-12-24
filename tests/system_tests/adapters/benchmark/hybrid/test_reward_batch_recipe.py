# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Exercise the same task batch through the real YAML loader and all three reward modes."""

import json

import pytest
import yaml

from corsi.adapters.benchmark.judge.reward_batch import freeze_batch, prepare_batch
from corsi.kernel.assembly import create_run
from corsi.kernel.recipe import load_recipe
from tests.system_tests.adapters.benchmark.hybrid.test_hybrid_coplay_recipe import _write_confirmed_manifest


@pytest.mark.replay_e2e
@pytest.mark.usefixtures("local_component_checks")
def test_reward_batch_modes(recipe_config, tmp_path):
    path = tmp_path / "batch.json"
    _write_confirmed_manifest(path)
    source = json.loads(path.read_text())
    rows = source["rows"]
    tasks = [{"task_id": row["plan"]["task_id"], "split": row["split"]} for row in rows]
    matches = {row["plan"]["task_id"]: {"row": row, "cards": {"confirmation": "v1"}} for row in rows}
    batch = prepare_batch(tasks, matches)
    approved = freeze_batch(
        batch, expected_id=batch["batch_id"], reviewer="fixture", resolutions=source["review"]["resolutions"]
    )
    path.write_text(json.dumps(approved))
    module = "tests.system_tests.adapters.benchmark.hybrid.hybrid_coplay_fixture"
    recipe_config["target"]["adapter"] = {"module": module, "name": "StrictReceiptTarget"}
    native = {"module": module, "name": "StrictReceiptNativeBenchmark", "config": {}}
    recipe_config["evaluation"]["benchmark"] = native
    for mode, status in [("official", "rejected_gate"), ("self", "promoted"), ("hybrid", "promoted")]:
        recipe_config["reward"] = {"mode": mode, "manifest": path.name}
        log = tmp_path / f"{mode}.jsonl"
        recipe_config["worker"]["client"]["config"] = {"log": str(log)}
        recipe_path = tmp_path / f"{mode}.yaml"
        recipe_path.write_text(yaml.safe_dump(recipe_config))
        with create_run(load_recipe(recipe_path), run_dir=tmp_path / mode) as run:
            result = run.run()
            parent, candidate = run.candidates()
            assert candidate["status"] == status
            expected = parent if mode == "official" else candidate
            assert result["selected_version"] == expected["snapshot_id"]
        assert ("confirm_and_zero_collateral" in log.read_text()) == (mode != "official")
