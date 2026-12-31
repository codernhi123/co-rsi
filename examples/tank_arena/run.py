"""Freeze current task and execute a bounded four-direction CO-RSI experiment."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import yaml


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", type=Path, default=Path("/opt/corsi"))
    parser.add_argument("--root", type=Path, default=Path("/experiment"))
    parser.add_argument("--export", type=Path, default=Path("/out"))
    parser.add_argument("--model-env", type=Path, default=Path("/model.env"))
    parser.add_argument("--optimize-seconds", type=int, default=1800)
    parser.add_argument("--rounds", type=int, default=1)
    args = parser.parse_args()
    os.umask(0o077)
    args.root.mkdir(parents=True, exist_ok=True, mode=0o700)
    args.root.chmod(0o700)
    from dotenv import dotenv_values
    if not 120 <= args.optimize_seconds <= 3600:
        parser.error("optimize-seconds must be 120..3600")
    if not 1 <= args.rounds <= 100:
        parser.error("rounds must be 1..100")
    values = dotenv_values(args.model_env)
    model = values.get("MODEL_NAME")
    key = values.get("CORSI_MODEL_API_KEY") or values.get("OPENAI_API_KEY")
    base = values.get("CORSI_MODEL_BASE_URL") or values.get("OPENAI_BASE_URL")
    if not all((model, key, base)):
        raise ValueError("MODEL_NAME, API key and base URL must exist in the selected environment")
    os.environ.update(CORSI_MODEL_API_KEY=key, CORSI_MODEL_BASE_URL=base, PYTHONUTF8="1")
    runtime = args.root / "runtime"
    runtime.mkdir(parents=True, exist_ok=False)
    for name in ("corsi", "examples/tank_arena"):
        shutil.copytree(args.platform / name, runtime / name,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    if (args.platform / "examples/__init__.py").is_file():
        shutil.copyfile(args.platform / "examples/__init__.py", runtime / "examples/__init__.py")
    shutil.copyfile(args.platform / "pyproject.toml", runtime / "pyproject.toml")
    os.environ["PYTHONPATH"] = str(runtime)
    recipe_path = runtime / "examples/tank_arena/recipe-container.yaml"
    recipe = yaml.safe_load(recipe_path.read_text())
    optimize = recipe["orchestrator"]["operators"]["optimize"]["config"]
    optimize["agent"]["model"] = model
    optimize["agent"]["args"][-1] = str(args.optimize_seconds)
    optimize["history_directory"] = str(args.root / "history")
    optimize["timeout"] = args.optimize_seconds + 100
    recipe["loop"].update(max_attempts=args.rounds,
                          total_timeout=args.rounds * (args.optimize_seconds + 600) + 3600)
    recipe["loop"]["stage_overrides"]["optimize"]["timeout"] = args.optimize_seconds + 160
    recipe_path.write_text(yaml.safe_dump(recipe, sort_keys=False))
    args.export.mkdir(parents=True, exist_ok=True)
    plan = dict(
        model=model,
        rounds=args.rounds,
        agents=4,
        worker_calls_max=4 * args.rounds,
        formal_matches_max=20 * args.rounds,
        showcase_matches_max=(args.rounds + 1) if recipe["orchestrator"]["config"].get("showcase") else 0,
        optimize_seconds=args.optimize_seconds,
        max_tokens=None,
        max_turns=None,
        cpus_training="CPU PyTorch",
        persistent_sessions=False,
        isolation="private-role-view+UID+Landlock",
        history="per-role readonly files",
        directions=dict(hunter="rules", collector="neural-training", guardian="search", tactician="expected-return"),
        recipe_sha256=hashlib.sha256(recipe_path.read_bytes()).hexdigest(),
        status="preflight",
    )
    shutil.copyfile(recipe_path, args.export / "recipe.yaml")
    run_dir = args.root / "run"

    def command(name, *items):
        with (args.export / f"{name}.stdout").open("w") as out, (args.export / f"{name}.stderr").open("w") as err:
            result = subprocess.run([sys.executable, "-u", "-m", "corsi", *items], cwd=runtime,
                                    env=dict(os.environ), stdout=out, stderr=err)
        print(name, result.returncode, flush=True)
        if result.returncode:
            raise RuntimeError(f"{name} exited {result.returncode}; inspect saved diagnostics")

    try:
        (args.export / "plan.json").write_text(json.dumps(plan, indent=2))
        command("doctor", "doctor", "--recipe", str(recipe_path), "--components", "--format", "json")
        command("prepare", "prepare", "--recipe", str(recipe_path), "--output", str(run_dir), "--format", "json")
        plan["status"] = "running"
        (args.export / "plan.json").write_text(json.dumps(plan, indent=2))
        command("run", "run", "--resume", "--output", str(run_dir), "--format", "json")
        command("report", "report", "--output", str(run_dir), "--format", "json")
        outcome = json.loads((args.export / 'run.stdout').read_text())
        rounds = outcome.get('group_rounds', [])
        plan['completed_rounds'] = len(rounds)
        plan['agent_outcomes'] = [{role: d['status'] for role, d in r.get('decisions', {}).items()}
                                  for r in rounds]
        plan["status"] = "completed" if len(rounds) == args.rounds and all(
            len(r.get('decisions', {})) == 4 and all(d['status'] != 'failed'
                for d in r['decisions'].values()) for r in rounds) else 'partial'
    except BaseException as exc:
        plan.update(status="failed", reason=type(exc).__name__)
        raise
    finally:
        (args.export / "plan.json").write_text(json.dumps(plan, indent=2))
        print("EXPERIMENT_STATE", json.dumps(plan), flush=True)


if __name__ == "__main__":
    main()
