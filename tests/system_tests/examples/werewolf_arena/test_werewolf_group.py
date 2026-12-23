# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Managed group Recipe with real task matches and offline edit Workers."""

import fcntl
import json
import shutil
import sys
import time

import pytest

from corsi.adapters.benchmark.games.werewolf.context.game.game import LANES
from corsi.adapters.target.games.werewolf import Target as WerewolfTarget
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from examples.werewolf_arena.src.managed import SEED, project, recipe

pytestmark = pytest.mark.replay_e2e


@pytest.mark.usefixtures("local_component_checks")
def test_real_task_recipe_freezes_opponents_rejects_equal_harness_and_resumes(tmp_path):
    source = tmp_path / "task"
    shutil.copytree(SEED, source, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    agents = {}
    trace = tmp_path / "edits.jsonl"
    for index, lane in enumerate(LANES):
        name = lane["id"]
        script = (
            "import json,sys; from pathlib import Path; "
            "root=Path(sys.argv[1]); name=sys.argv[3]; p=root/('agents/'+name+'/harness.json'); "
            "v=json.loads(p.read_text()); "
            + ("v['system']+=' candidate'; p.write_text(json.dumps(v)); " if index in (0, 4) else "")
            + "f=open(sys.argv[4],'a'); f.write(json.dumps({'agent':name})+'\\n'); f.close()"
        )
        agents[name] = dict(
            backend="command",
            command=sys.executable,
            args=["-c", script, "{workspace}", "{prompt_file}", name, str(trace)],
            env=["PYTHONPATH"],
        )
    config = recipe(
        source,
        rounds=1,
        games=6,
        optimize_seconds=30,
        decision_seconds=5,
        game_seconds=30,
        mode="preview",
        role_agents=agents,
        rollout_workers=4,
    )
    config["target"]["adapter"]["module"] = __name__
    directory = tmp_path / "run"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:

        def interrupted(label):
            if label == "group:candidate-evaluations-recorded":
                raise InterruptedError("after independent candidate reports, before Gates")

        run._kernel.checkpoint = interrupted
        with pytest.raises(InterruptedError, match="before Gates"):
            run.run()
    before = {
        path.relative_to(directory).as_posix(): path.read_bytes()
        for path in (directory / "task-evidence").rglob("summary.json")
    }
    assert len(before) == 18
    with resume_run(directory) as run:
        result = run.run()
    decisions = result["group_rounds"][0]["decisions"]
    assert {name: row["status"] for name, row in decisions.items()} == {
        lane["id"]: "rejected_gate" if i in (0, 4) else "no_change" for i, lane in enumerate(LANES)
    }
    assert len(trace.read_text().splitlines()) == 6
    projected = project(directory)
    assert len(projected["rounds"]) == 1
    assert all(not d["promoted"] for d in projected["rounds"][0]["decisions"].values())
    assert all(0 <= d["baseline"]["balanced_win_rate"] <= 1 for d in projected["rounds"][0]["decisions"].values())
    summaries = [json.loads(raw) for raw in before.values()]
    assert all(row["result"]["mode"] == "preview" for row in summaries)
    snapshots = json.loads((directory / "batch-snapshots.json").read_text())
    calls = [
        dict(
            snapshot=value["snapshot"],
            ordinal=snapshots.index(value["snapshot"]),
            start=value["started_at"],
            end=value["finished_at"],
        )
        for value in summaries
    ]
    first = [call for call in calls if call["ordinal"] == 1]
    second = [call for call in calls if call["ordinal"] == 2]
    assert len(first) == len(second) == 6
    assert min(call["start"] for call in second) < max(call["end"] for call in first)
    points = sorted([(call["start"], 1) for call in calls] + [(call["end"], -1) for call in calls])
    active = peak = 0
    for _, delta in points:
        active += delta
        peak = max(peak, active)
    assert peak == 4
    with resume_run(directory) as run:
        assert run.run() == result
    assert len(trace.read_text().splitlines()) == 6
    assert {
        path.relative_to(directory).as_posix(): path.read_bytes()
        for path in (directory / "task-evidence").rglob("summary.json")
    } == before


class Target(WerewolfTarget):
    def execute(self, snapshot_id, task, *, timeout):
        registry = self.directory / "batch-snapshots.json"
        with registry.open("a+") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            stream.seek(0)
            snapshots = json.loads(stream.read() or "[]")
            if snapshot_id not in snapshots:
                snapshots.append(snapshot_id)
                stream.seek(0)
                stream.truncate()
                json.dump(snapshots, stream)
                stream.flush()
            ordinal = snapshots.index(snapshot_id)
        marker = self.directory / "second-candidate-started"
        if ordinal == 2:
            marker.touch()
        started = time.monotonic()
        if ordinal == 1 and task.task_id.endswith(("@seat-4", "@seat-5")):
            # A per-candidate scheduler cannot pass this barrier: it must admit
            # a different candidate while the first still owns its tail calls.
            deadline = started + 15
            while not marker.exists():
                if time.monotonic() > deadline:
                    raise RuntimeError("Candidate tail never shared rollout capacity")
                time.sleep(0.01)
        return super().execute(snapshot_id, task, timeout=timeout)
