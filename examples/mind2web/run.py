# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run the supplied offline Mind2Web Recipe in a fresh directory."""

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

from corsi.adapters.benchmark.mind2web.data import prepare
from examples.mind2web.summarize import summarize

HERE = Path(__file__).resolve().parent


def corsi(*arguments):
    return subprocess.run(
        [sys.executable, "-m", "corsi", *arguments, "--format", "json"],
        check=True, stdout=subprocess.PIPE, text=True,
    ).stdout


def evaluate(directory, mode, shards, include_prefix):
    root = Path(tempfile.mkdtemp(prefix=f"{mode}-", dir=directory)).resolve()
    sys.stderr.write(f"Mind2Web output: {root}\n")
    dataset = prepare(directory, shards, include_prefix=include_prefix, destination=root)
    recipe = yaml.safe_load((HERE / "recipe.yaml").read_text(encoding="utf-8"))
    recipe["target"]["source"] = str(HERE / "seed")
    recipe["evaluation"]["benchmark"]["config"].update(train=str(dataset), mode=mode)
    config = root / "recipe.yaml"
    config.write_text(yaml.safe_dump(recipe), encoding="utf-8")
    return evaluate_recipe(config, root / "run")


def evaluate_recipe(config, output):
    """Summarize a committed incomplete evaluation without hiding command failures."""
    prepared = json.loads(corsi("prepare", "--config", config, "--output", output))
    try:
        corsi("evaluate", "--output", output, "--snapshot", prepared["root_id"],
              "--split", "val", "--evaluation-id", "internal-val")
    except subprocess.CalledProcessError as error:
        if error.returncode != 1:
            raise
        result = summarize(output, "internal-val")
        if result["status"] != "no-score":
            raise
    else:
        result = summarize(output, "internal-val")
    result["output"] = str(output)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=Path(".cache/mind2web"))
    parser.add_argument("--mode", choices=("cross_task", "cross_website", "cross_domain"), default="cross_task")
    parser.add_argument("--shards", type=int, nargs="+", default=[10])
    parser.add_argument("--include-prefix", action="store_true")
    args = parser.parse_args()
    summary = evaluate(args.directory, args.mode, args.shards, args.include_prefix)
    sys.stdout.write(json.dumps(summary, indent=2) + "\n")
    if summary["status"] != "scored":
        sys.exit(1)
