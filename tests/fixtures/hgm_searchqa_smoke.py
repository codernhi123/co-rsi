# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prepare an offline HGM Recipe; run it with the public CLI."""

import argparse
from pathlib import Path

import yaml

from corsi.adapters.benchmark.searchqa.data import build_local, write_local_dataset
from tests.support.recipe import make_config


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    prepare(args.destination.resolve())


def prepare(destination):
    """Write the SearchQA fixture and return its Recipe path."""
    destination.mkdir()
    config = make_config(destination)
    project = Path(__file__).resolve().parents[2]
    recipe = project / "corsi/algorithm/hgm/recipe.yaml"
    fragment = yaml.safe_load(recipe.read_text(encoding="utf-8"))
    members = project / "tests/fixtures/experiment-composition/datasets/local/searchqa"
    splits = {split: members / f"{split}.jsonl" for split in ("train", "val", "test")}
    manifest, payloads = build_local(splits, "text_em_f1", cancelled=lambda: False)
    write_local_dataset(destination / "dataset", manifest, payloads)
    config["target"]["adapter"] = dict(module="tests.support.hgm_smoke", name="Target")
    config["orchestrator"] = fragment["orchestrator"]
    config["orchestrator"]["config"].update(max_task_evals=4, eval_random_level=0.0)
    config["loop"]["max_attempts"] = 1
    config["evaluation"].update(
        primary_metric="correct",
        benchmark=dict(
            module="corsi.adapters.benchmark.searchqa.benchmark", name="SearchQAText",
            config=dict(source="local", manifest="dataset/manifest.json"),
        ),
    )
    recipe_path = destination / "recipe.yaml"
    recipe_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    return recipe_path


if __name__ == "__main__":
    main()
