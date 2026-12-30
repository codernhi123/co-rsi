# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Opt-in pinned JVM checks. No remote model, hidden Test evaluation or runtime fetch."""

import asyncio
import json
import os
import shutil
import time
from pathlib import Path

import httpx
import pytest
import yaml

from corsi.adapters.benchmark.scienceworld import data, simulator
from corsi.adapters.benchmark.scienceworld.environment import ScienceWorldEnvironment, run_simulator
from corsi.application.experiment import prepare_experiment
from corsi.cli import main as cli_main
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder
from corsi.kernel.recipe import load_recipe
from corsi.report.reporting import committed_prepared, open_committed_archive
from tests.support.paths import PROJECT
from tests.support.scienceworld import assert_skill_read, scripted_agent

pytestmark = pytest.mark.live_env
EXAMPLE = PROJECT / "examples/scienceworld"


@pytest.fixture
def interpreter():
    path = os.environ.get("CORSI_SCIENCEWORLD_PYTHON")
    if path:
        return str(Path(path).absolute())
    default = EXAMPLE / ".venvs/scienceworld/bin/python"
    if not default.is_file():
        pytest.skip("Install the example JVM environment or set CORSI_SCIENCEWORLD_PYTHON")
    return str(default)


def test_real_train_final_scores(interpreter):
    game = dict(family="find-plant", variation=0)
    enter = ["open door to greenhouse", "go to greenhouse"]

    def replay(actions):
        return asyncio.run(run_simulator(interpreter, dict(game=game, actions=actions), 45))

    # Measured independently through ScienceWorldEnv 1.2.3, no simplifications.
    partial = replay(enter)
    assert partial["raw_score"] == 17 and partial["moves"] == 2 and not partial["done"]
    assert replay(enter) == partial
    failed = replay([*enter, "focus on agent"])
    assert failed["raw_score"] == -100 and failed["moves"] == 3 and failed["done"]
    with pytest.raises(RuntimeError, match="ScienceWorld failed"):
        replay([*enter, "focus on agent", "wait"])


def test_long_train_replay_across_rooms(interpreter, tmp_path):
    game = dict(family="find-plant", variation=0)
    task = data.make_task("train", game)
    actions = [
        "open door to greenhouse", "go to greenhouse", "go to hallway",
        "open door to art studio", "go to art studio",
    ] + ["look around"] * 95

    async def interact():
        env = ScienceWorldEnvironment(interpreter, "long-train")
        deadline = time.time() + 90
        try:
            handle = await env.start(task, game, snapshot_id="base", working_dir=tmp_path, deadline=deadline)
            endpoint = handle.endpoint
            async with httpx.AsyncClient(trust_env=False, timeout=15) as client:
                for action in actions:
                    reply = await client.post(
                        endpoint.url, headers={"Authorization": "Bearer " + endpoint.token},
                        json=dict(name=simulator.TOOL, arguments=dict(action=action)),
                    )
                    reply.raise_for_status()
            view = json.loads(reply.json()["output"])
            assert view["done"] is True and view["steps"] == 100
            assert "art studio" in view["observation"].lower() and "cup (containing" in view["observation"]
            return await env.finish(task, snapshot_id="base", archive_dir=tmp_path, deadline=deadline)
        finally:
            await env.close()

    ref = asyncio.run(interact())
    receipt = json.loads((tmp_path / ref["path"]).read_bytes())
    assert receipt["actions"] == actions
    replay = asyncio.run(run_simulator(interpreter, dict(game=game, actions=actions), 60))
    assert replay["moves"] == 5 and replay["steps"] == 100 and replay["done"] is True
    assert simulator.replay_digest(replay) == receipt["replay_sha256"]


@pytest.fixture
def example(interpreter, tmp_path):
    source = tmp_path / "input"
    shutil.copytree(EXAMPLE / "seed", source / "seed")
    options = yaml.safe_load((EXAMPLE / "recipe.yaml").read_bytes())
    options["evaluation"]["benchmark"]["config"]["scienceworld_python"] = interpreter
    config = source / "recipe.yaml"
    config.write_text(yaml.safe_dump(options), encoding="utf-8")
    return config


def test_real_training_success_is_replayed(example, tmp_path, monkeypatch):
    options = yaml.safe_load(example.read_bytes())
    options["evaluation"]["benchmark"]["config"].update(seed=161, counts=dict(train=1, val=1, test=1))
    example.write_text(yaml.safe_dump(options), encoding="utf-8")
    output = tmp_path / "run"
    # Hand-scripted for Train 0 only. "look around" costs a call but no simulator move.
    actions = [
        "open door to greenhouse", "go to greenhouse", "look around", "focus on adult pea plant",
        "pick up adult pea plant", "go to hallway", "open door to kitchen", "go to kitchen",
        "move adult pea plant to red box",
    ]
    with scripted_agent(monkeypatch, actions) as requests:
        recipe = prepare_experiment(example, tmp_path / "stage", offline=True)
        with create_run(load_recipe(recipe), run_dir=output) as run:
            prepared = committed_prepared(open_committed_archive(output))
            train, = [task for task in prepared["tasks"] if task["split"] == "train"]
            assert train["execution_input"]["environment"] == dict(family="find-plant", variation=0)
            report = run.evaluate(run.root_id, "train", evaluation_id="scienceworld-train")
        assert_skill_read(requests)
        assert len(requests) == len(actions) + 2
    assert report["valid"] == report["planned"] == 1
    assert report["items"][0]["score_source"] == "graded" and report["metrics"]["score"] == 100
    evidence, = output.rglob("scienceworld-replay.json")
    replay = json.loads(evidence.read_bytes())["replay"]
    assert replay["done"] is True and replay["raw_score"] == 100
    assert replay["steps"] == len(actions) and replay["moves"] == 8


def test_cli_offline_resume_sealed_val_without_rerunning_agent(example, tmp_path, monkeypatch, capsys):
    config = example
    source = config.parent
    output = tmp_path / "run"

    def invoke(*args, directory=output):
        assert cli_main([*args, "--output", str(directory), "--format", "json"]) == 0
        return json.loads(capsys.readouterr().out)

    record = EvaluationRecorder.__call__

    def interrupt(self, fact):
        record(self, fact)
        if fact["kind"] == "call" and fact["call"]["stage"] == "execute":
            raise SystemExit(79)

    with scripted_agent(monkeypatch, ["look around"]) as requests:
        stage = tmp_path / "experiment"
        invoke("prepare", "--config", str(config), "--offline", directory=stage)
        recipe = stage / "input/recipe.yaml"
        root = invoke("prepare", "--recipe", str(recipe), "--offline")["root_id"]
        original = committed_prepared(open_committed_archive(output))
        assert len(original["tasks"]) == 4 and not original["public_artifacts"]
        assert original["conditions"]["grader_id"] == "scienceworld:1.2.3:final-score-v1"
        shutil.rmtree(source)
        shutil.rmtree(stage)
        with monkeypatch.context() as patch:
            patch.setattr(EvaluationRecorder, "__call__", interrupt)
            with resume_run(output) as run, pytest.raises(SystemExit, match="79"):
                run.evaluate(root, "val", evaluation_id="scienceworld-val")
        capsys.readouterr()
        assert len(requests) == 3
        assert_skill_read(requests)
        assert not list(output.rglob("scienceworld-replay.json"))
        sealed = set((output / "target-outputs").glob("*.json"))
        assert len(sealed) == 1
        args = ("evaluate", "--snapshot", root, "--split", "val", "--evaluation-id", "scienceworld-val")
        report = invoke(*args)
        assert report["valid"] == report["planned"] == report["coverage"] == 1
        assert report["failure_scored"] == report["metrics"]["score"] == 0
        assert report["items"][0]["score_source"] == "graded"
        assert invoke(*args)["items"] == report["items"]
        assert set((output / "target-outputs").glob("*.json")) == sealed
        assert len(requests) == 3
        assert committed_prepared(open_committed_archive(output)) == original
        visible = json.dumps(requests)
        for key in ("scienceworld.json", "variationIdx", "raw_score", "getGold", "target-outputs", "/finish"):
            assert key not in visible
        evidence, = output.rglob("scienceworld-replay.json")
        replay = json.loads(evidence.read_bytes())["replay"]
        assert replay["raw_score"] == 0 and replay["steps"] == 1
