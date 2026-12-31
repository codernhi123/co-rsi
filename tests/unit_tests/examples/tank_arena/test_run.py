"""Check the tank launcher against the official recipe without model calls."""

import hashlib
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import yaml

from examples.tank_arena import run
from tests.support.paths import PROJECT


def test_launcher_freezes_seed_and_exports_run_plan(tmp_path, monkeypatch):
    work = tmp_path / "experiment"
    export = tmp_path / "export"
    model_env = tmp_path / "model.env"
    model_env.write_text("MODEL_NAME=test\nOPENAI_API_KEY=fixture\nOPENAI_BASE_URL=http://localhost\n")
    monkeypatch.setattr(sys, "argv", [
        "run.py", "--platform", str(PROJECT), "--root", str(work), "--export", str(export),
        "--model-env", str(model_env), "--rounds", "2", "--optimize-seconds", "300",
    ])
    for key in ("CORSI_MODEL_API_KEY", "CORSI_MODEL_BASE_URL", "PYTHONUTF8", "PYTHONPATH"):
        monkeypatch.setenv(key, "")
    calls = []
    decisions = {role: {"status": "no_change"} for role in ("hunter", "guardian", "collector", "tactician")}

    def cli(argv, *, cwd, env, stdout, stderr):
        calls.append(argv[4])
        assert cwd == work / "runtime"
        if argv[4] == "prepare":
            recipe = Path(argv[argv.index("--recipe") + 1])
            assert recipe == cwd / "examples/tank_arena/recipe-container.yaml"
            config = yaml.safe_load(recipe.read_bytes())
            seed = recipe.parent / config["target"]["source"]
            assert {p.parent.name for p in seed.glob("agents/*/policy.js")} == set(decisions)
            assert config["loop"]["max_attempts"] == 2
            assert config["orchestrator"]["operators"]["optimize"]["config"]["agent"]["model"] == "test"
        if argv[4] == "run":
            json.dump({"group_rounds": [{"decisions": decisions}] * 2}, stdout)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(run.subprocess, "run", cli)
    previous = os.umask(0o077)
    try:
        run.main()
    finally:
        os.umask(previous)
    assert calls == ["doctor", "prepare", "run", "report"]
    plan = json.loads((export / "plan.json").read_bytes())
    assert plan["status"] == "completed" and plan["completed_rounds"] == 2
    assert plan["worker_calls_max"] == 8 and plan["optimize_seconds"] == 300
    assert plan["recipe_sha256"] == hashlib.sha256((export / "recipe.yaml").read_bytes()).hexdigest()
