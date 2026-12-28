# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real train-only TextWorld replay. Scripted tool calls replace model calls, never scoring."""

import asyncio
import json
from pathlib import Path
from zipfile import ZipFile

import pytest
import yaml

from corsi.adapters.benchmark.alfworld import process
from corsi.adapters.benchmark.alfworld.benchmark import ALFWorldBenchmark
from corsi.adapters.benchmark.alfworld.data import DATASET, pins
from corsi.adapters.benchmark.pinned_data import digest
from corsi.adapters.target.local import LocalTarget
from corsi.application.experiment import prepare_validated_experiment, validate_experiment
from corsi.contracts.benchmark import AdapterError, Task
from corsi.harness.liteagent.runner import LiteAgentAdapter
from corsi.kernel.evaluation.evaluator import _execution_result
from corsi.substrate.metering.external_usage import UsageStats
from corsi.substrate.preparation import PreparationContext, ScoringContext
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.paths import PROJECT

SKILL = "skills/alfworld/SKILL.md"
EXPERIMENT = PROJECT / "examples/alfworld/tsi.yaml"


@pytest.mark.live_env
def test_real_train_episode_replay_and_step_limit(tmp_path, monkeypatch, local_component_checks):
    options = yaml.safe_load(EXPERIMENT.read_text())["evaluation"]["benchmark"]["config"]
    DATASET.resolve_input_paths(options, EXPERIMENT.parent)
    if not Path(options["archive"]).is_file() or not Path(options["alfworld_python"]).is_file():
        pytest.skip("Install the isolated simulator and cache the official zip per examples/alfworld/README.md")
    for key in ("MODEL_NAME", "WORKER_MODEL_NAME", "OPENAI_API_KEY"):
        monkeypatch.setenv(key, "offline-fixture")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.invalid/v1")
    plan = validate_experiment(EXPERIMENT, tmp_path / "input", offline=True)
    path = prepare_validated_experiment(plan, tmp_path / "stage", offline=True)
    recipe = yaml.safe_load(path.read_bytes())
    source = path.parent / "source"
    config = ALFWorldBenchmark.resolve_config(recipe["evaluation"]["benchmark"]["config"], base_dir=path.parent)
    run = tmp_path / "run"
    prepared = ALFWorldBenchmark.prepare(config, PreparationContext(run, "run", "prepare", None))
    task = Task(**prepared["tasks"][0])
    name, path_hash, sha = pins()[0]
    assert task.task_id == name == "train:0000" and task.split == "train" and task.content_id == sha
    # This test obtains an action script only from the first training game.
    with ZipFile(options["archive"]) as archive:
        member = next(key for key in archive.namelist() if digest(key.encode()) == path_hash)
        assert member.startswith("json_2.1.1/train/")
        commands = json.loads(archive.read(member))["walkthrough"]
    assert 0 < len(commands) < 50
    target = LocalTarget.from_runtime(
        recipe["target"]["adapter"]["config"],
        dict(directory=run, run_id="run", conditions=prepared["conditions"]["execution"]),
    )
    context = ScoringContext(prepared, config, directory=run, run_id="run", root_id="root")
    grader = ALFWorldBenchmark.create(prepared, context)
    store = SnapshotStore(run, FileRules(lambda _: True, "test"))
    observed = []

    async def scripted(self, candidate, prompt, working_dir, ctx):
        marker = (Path(candidate) / SKILL).read_text().splitlines()[-1]
        assert "walkthrough" not in prompt and "pddl_problem" not in prompt
        observed.append(marker)
        runtime_tools = ctx["runtime_tools"]
        actions = commands if marker == "solve" else ["look"] * 51
        import httpx

        async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
            for action in actions:
                resp = await client.post(
                    runtime_tools["url"],
                    json={"name": "alfworld_step", "arguments": {"action": action}},
                    headers={"Authorization": f"Bearer {runtime_tools['token']}"},
                )
                resp.raise_for_status()
                state = json.loads(resp.json()["output"])
        assert state["done"] and state["steps"] == min(50, len(actions))
        assert state["won"] is (marker == "solve")
        usage = UsageStats(prompt_tokens=5, completion_tokens=2, total_tokens=7, llm_calls=1)
        return "I won!", [], usage, None

    monkeypatch.setattr(LiteAgentAdapter, "run_host", scripted)
    base = (source / SKILL).read_text()
    for marker, expected in (("solve", 1), ("exhaust", 0)):  # test-lint: allow-loop (sequential solve/exhaust episodes sharing prepared run and observed order)
        (source / SKILL).write_text(base + marker + "\n")
        paths = [p.relative_to(source).as_posix() for p in source.rglob("*") if p.is_file()]
        snapshot = store.capture(source, paths)
        target.validate_candidate(snapshot.files)
        result = target.execute(snapshot.snapshot_id, task, timeout=60)
        execution = _execution_result(result, task, snapshot.snapshot_id, target)
        assert result["token_usage"]["usage"] == dict(input_tokens=5, output_tokens=2)
        assert "answer" not in result
        monkeypatch.setenv("CORSI_EXECUTION_ID", "grade-" + marker)
        scored = grader.grade(task, execution, timeout=60)
        assert scored["scores"] == dict(success=expected)
        report = json.loads((run / scored["artifacts"][0]["path"]).read_bytes())["report"]
        assert report == dict(won=bool(expected), steps=len(commands) if expected else 50)
        for changed in (
            dict(snapshot_id="other"),
            dict(result_artifacts={}),
            dict(status="failed"),
        ):
            with pytest.raises(AdapterError) as error:
                grader.grade(task, dict(execution, **changed), timeout=60)
            assert error.value.fatal
    assert observed == ["solve", "exhaust"]
    context.config["alfworld_python"] = "other"
    with pytest.raises(ValueError, match="interpreter changed"):
        ALFWorldBenchmark.create(prepared, context)
    with pytest.raises(TimeoutError):
        asyncio.run(process.run_simulator(options["alfworld_python"], {}, run, 0.001))
