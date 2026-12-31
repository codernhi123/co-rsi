"""Freeze the symmetric kitchen task and execute a bounded CO-RSI experiment."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

from corsi.adapters.benchmark.binding import resolve_reference, resolve_type


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", type=Path, default=Path("/opt/corsi"))
    parser.add_argument("--root", type=Path, default=Path("/experiment"))
    parser.add_argument("--export", type=Path, default=Path("/out"))
    parser.add_argument("--model-env", type=Path, default=Path("/model.env"))
    parser.add_argument("--optimize-seconds", type=int, default=1800)
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--self-play", action="store_true", help="One optimizer, one policy shared by all four seats")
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
    for name in ("src", "library", "adapters", "config", "examples/kitchen_coop"):
        shutil.copytree(args.platform / name, runtime / name,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    shutil.copyfile(args.platform / "examples/__init__.py", runtime / "examples/__init__.py")
    shutil.copyfile(args.platform / "pyproject.toml", runtime / "pyproject.toml")
    os.environ["PYTHONPATH"] = str(runtime) + ":" + str(runtime / "src")
    case = runtime / 'examples/kitchen_coop'
    recipe_path = case / ('selfplay.yaml' if args.self_play else 'recipe-container.yaml')
    recipe = yaml.safe_load(recipe_path.read_text())
    optimize = recipe["orchestrator"]["operators"]["optimize"]["config"]
    optimize["agent"]["model"] = model
    optimize["agent"]["args"][-1] = str(args.optimize_seconds)
    if args.self_play:
        optimize['session_service']['config']['history_directory'] = str(args.root / 'selfplay-history')
    else:
        optimize["history_directory"] = str(args.root / "history")
    optimize["timeout"] = args.optimize_seconds + 100
    recipe["loop"].update(max_attempts=args.rounds,
                          total_timeout=args.rounds * (args.optimize_seconds + 3600) + 3600)
    recipe["loop"]["stage_overrides"]["optimize"]["timeout"] = args.optimize_seconds + 160
    recipe_path.write_text(yaml.safe_dump(recipe, sort_keys=False))
    args.export.mkdir(parents=True, exist_ok=True)
    binding = recipe['evaluation']['benchmark']
    benchmark_type = resolve_type(binding)
    config = benchmark_type.resolve_config(
        resolve_reference(binding)["config"], base_dir=recipe_path.parent
    )
    prepared_tasks = benchmark_type.prepare(config, None)["tasks"]
    validation_seeds = [t['public_input']['seed'] for t in prepared_tasks if t['split'] == 'val']
    train_count = sum(t["split"] == "train" for t in prepared_tasks)
    test_count = sum(t["split"] == "test" for t in prepared_tasks)
    group = recipe["orchestrator"].get("config", {})
    if args.self_play:
        formal_matches = len(validation_seeds) + (train_count + 2 * len(validation_seeds)) * args.rounds
    else:
        formal_matches = 20 * len(validation_seeds) * args.rounds
        if group.get("report_train"):
            formal_matches += train_count * (args.rounds + 1)
    plan = dict(model=model, rounds=args.rounds, agents=1 if args.self_play else 4,
                seats=4, self_play=args.self_play, worker_calls_max=(1 if args.self_play else 4) * args.rounds,
                formal_matches_max=formal_matches + test_count, formal_test_matches_max=test_count,
                formal_validation_seeds=validation_seeds, public_self_validation_seed=17,
                suggested_training_seeds='17001 + group_round (zero-based)' if not args.self_play else 'agent-selected',
                showcase_matches_max=(args.rounds + 1) if group.get("showcase") else 1,
                optimize_seconds=args.optimize_seconds, max_tokens=None,
                max_turns=None, cpus_training="CPU PyTorch", persistent_sessions=False,
                isolation="UID+Landlock" if args.self_play else "private-role-view+UID+Landlock",
                history="framework attempt history" if args.self_play else "per-role readonly files",
                task_prompt="context/OBJECTIVE.md", method_selection="autonomous",
                prescribed_algorithms=False, prescribed_roles=False, prescribed_signals=False,
                objective_sha256=hashlib.sha256((recipe_path.parent /
                    recipe["target"]["source"] / 'context/OBJECTIVE.md').read_bytes()).hexdigest(),
                recipe_sha256=hashlib.sha256(recipe_path.read_bytes()).hexdigest(), status="preflight")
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
        if args.self_play:
            plan['status'] = 'completed' if outcome.get('reason') == 'attempt_limit' else 'partial'
            plan['reason'] = outcome.get('reason')
        else:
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
