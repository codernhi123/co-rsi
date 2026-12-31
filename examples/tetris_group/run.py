# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Freeze and run the official six-direction Tetris recipe in the managed CPU image."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import yaml


def freeze(platform, root):
    runtime = root / "runtime"
    runtime.mkdir(parents=True)
    case = Path("examples/tetris_group")
    for relative in ("corsi", case):
        shutil.copytree(
            platform / relative, runtime / relative,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
    if (platform / "examples/__init__.py").is_file():
        shutil.copyfile(platform / "examples/__init__.py", runtime / "examples/__init__.py")
    shutil.copyfile(platform / "pyproject.toml", runtime / "pyproject.toml")
    return runtime, runtime / case / "recipe-container.yaml"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--platform", type=Path, default=Path("/opt/corsi"))
    parser.add_argument("--root", type=Path, default=Path("/work/experiment"))
    parser.add_argument("--export", type=Path, default=Path("/out"))
    parser.add_argument("--model-env", type=Path, default=Path("/model.env"))
    args = parser.parse_args()
    args.root = args.root.resolve()
    args.export = args.export.resolve()
    from dotenv import dotenv_values

    values = dotenv_values(args.model_env)
    model = values["MODEL_NAME"]
    os.environ.update(
        CORSI_MODEL_API_KEY=values["OPENAI_API_KEY"],
        CORSI_MODEL_BASE_URL=values["OPENAI_BASE_URL"],
        PYTHONUTF8="1",
    )
    runtime, recipe_path = freeze(args.platform, args.root)
    recipe = yaml.safe_load(recipe_path.read_text())
    optimize = recipe["orchestrator"]["operators"]["optimize"]["config"]
    optimize["agent"]["model"] = model
    optimize["history_directory"] = str(args.root / "tetris-history")
    recipe_path.write_text(yaml.safe_dump(recipe, sort_keys=False))
    os.environ["PYTHONPATH"] = str(runtime)
    args.export.mkdir(exist_ok=True, parents=True)
    plan = dict(
        model=model,
        rounds=recipe["loop"]["max_attempts"],
        agents=recipe["orchestrator"]["config"]["num_agents"],
        required_training=["distillation", "self-play"],
        recipe_sha256=hashlib.sha256(recipe_path.read_bytes()).hexdigest(),
        status="preflight",
    )
    (args.export / "plan.json").write_text(json.dumps(plan, indent=2))
    shutil.copyfile(recipe_path, args.export / "recipe.yaml")
    run_dir = args.root / "run"

    def command(*items):
        return subprocess.run(
            [sys.executable, "-m", "corsi", *items], cwd=runtime, env=dict(os.environ), check=True
        )

    try:
        command("doctor", "--recipe", str(recipe_path), "--components", "--format", "json")
        command("prepare", "--recipe", str(recipe_path), "--output", str(run_dir))
        plan["status"] = "running"
        (args.export / "plan.json").write_text(json.dumps(plan, indent=2))
        command("run", "--resume", "--output", str(run_dir))
        command("report", "--output", str(run_dir))
        plan["status"] = "completed"
    except BaseException as exc:
        plan.update(status="failed", reason=type(exc).__name__)
        raise
    finally:
        (args.export / "plan.json").write_text(json.dumps(plan, indent=2))
        # Native state and run remain on the named volume, including failed evidence.
        sys.stdout.write(f"EXPERIMENT_STATE {json.dumps(plan)}\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
