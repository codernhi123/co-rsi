"""Check the Tetris user's launcher and exported plan without starting Workers."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from examples.tetris_group import run
from tests.support.paths import PROJECT


@pytest.mark.parametrize("fail_run", [False, True], ids=["completed", "failed"])
def test_launcher_uses_frozen_official_recipe(tmp_path, monkeypatch, fail_run):
    root = tmp_path / "work"
    export = tmp_path / "export"
    env_file = tmp_path / "model.env"
    env_file.write_text("MODEL_NAME=test-model\nOPENAI_API_KEY=fixture\nOPENAI_BASE_URL=http://localhost\n")
    monkeypatch.setattr(sys, "argv", [
        "run.py", "--platform", str(PROJECT), "--root", str(root),
        "--export", str(export), "--model-env", str(env_file),
    ])
    for key in ("CORSI_MODEL_API_KEY", "CORSI_MODEL_BASE_URL", "PYTHONUTF8", "PYTHONPATH"):
        monkeypatch.setenv(key, "")
    runtime = root / "runtime"
    case = Path("examples/tetris_group")
    recipe = runtime / case / "recipe-container.yaml"
    output = str(root / "run")
    calls = []

    def cli(argv, *, cwd, env, check):
        assert cwd == runtime and check
        assert argv[:3] == [sys.executable, "-m", "corsi"]
        calls.append(argv[3:])
        if fail_run and argv[3] == "run":
            raise subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(run.subprocess, "run", cli)
    if fail_run:
        with pytest.raises(subprocess.CalledProcessError):
            run.main()
    else:
        run.main()

    expected = [
        ["doctor", "--recipe", str(recipe), "--components", "--format", "json"],
        ["prepare", "--recipe", str(recipe), "--output", output],
        ["run", "--resume", "--output", output],
    ]
    if not fail_run:
        expected.append(["report", "--output", output])
    assert calls == expected
    source = yaml.safe_load((PROJECT / case / "recipe-container.yaml").read_text())
    optimize = source["orchestrator"]["operators"]["optimize"]["config"]
    optimize["agent"]["model"] = "test-model"
    optimize["history_directory"] = str(root / "tetris-history")
    payload = recipe.read_bytes()
    assert yaml.safe_load(payload) == source
    assert (export / "recipe.yaml").read_bytes() == payload
    seed = Path(source["target"]["source"])
    roles = json.loads((recipe.parent / seed / "context/task.json").read_bytes())["agents"]
    assert len(roles) == 6
    for role in roles:
        policy = seed / "agents" / role["id"] / "policy.mjs"
        assert (recipe.parent / policy).read_bytes() == (PROJECT / case / policy).read_bytes()
    plan = json.loads((export / "plan.json").read_bytes())
    assert plan["recipe_sha256"] == hashlib.sha256(payload).hexdigest()
    assert plan["status"] == ("failed" if fail_run else "completed")
    if fail_run:
        assert plan["reason"] == "CalledProcessError"
