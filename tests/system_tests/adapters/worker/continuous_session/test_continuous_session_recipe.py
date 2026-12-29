# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Explicit Recipe assembly and offline continuous-turn execution."""

import json
import os
from pathlib import Path

import pytest
import yaml

from corsi.adapters.worker.continuous_session.driver import DriverCapabilities, SessionDriver
from corsi.adapters.worker.continuous_session.manager import TURN_IDENTITY, read_json, write_json
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import load_recipe
from tests.support.paths import PROJECT
from tests.unit_tests.adapters.worker.continuous_session.session_inputs import (
    recipe_with_continuous_session,
    session_directory,
)

pytestmark = pytest.mark.replay_e2e


class RecipeSessionDriver(SessionDriver):
    """No network/model fixture behind the normal trusted extension interface."""

    backend = "recipe-offline"
    capabilities = DriverCapabilities(True, False, False, True)

    def normalize_config(self, config):
        if config != {"env_names": ["PYTHONPATH"]}:
            raise ValueError("Fixture only accepts its explicit import environment")
        return dict(config)

    def run_turn(self, turn, workspace, prompt_file, state_dir):
        checkpoint = Path(turn["directory"]) / "recipe-native.json"
        prior = read_json(checkpoint) if checkpoint.exists() else None
        sid = prior["session_id"] if prior else "recipe-native-session"
        if turn["previous_session_id"] != (sid if prior else None):
            raise ValueError("Conversation identity was not preserved")
        history = prior["history"] if prior else []
        source = workspace / "solver.py"
        history.append(
            dict(
                parent=source.read_text(),
                parent_snapshot=turn["parent_snapshot"],
                attempt_id=turn["attempt_id"],
                prompt=prompt_file.read_text(),
            )
        )
        source.write_text(source.read_text() + f"# offline candidate {len(history)}\n")
        write_json(checkpoint, dict(session_id=sid, history=history))
        identity = {
            key: turn[key]
            for key in TURN_IDENTITY
        }
        write_json(
            Path(turn["receipt_path"]),
            dict(
                identity,
                status="completed",
                dispatched=True,
                safe_to_resume=True,
                native_session_id=sid,
                resumed=bool(prior),
                history_evidence=dict(prior_turns=len(history) - 1),
            ),
        )
        return dict(status="completed", native_session_id=sid)


@pytest.mark.skipif(os.name != "posix", reason="Managed executor requires POSIX")
@pytest.mark.usefixtures("direct_evaluation")
def test_formal_recipe_two_turns_keep_session_and_rejected_parent(recipe_config, tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(PROJECT))
    value = recipe_with_continuous_session(recipe_config, tmp_path)
    value["loop"].update(max_attempts=2, stage_timeout=40, total_timeout=180)
    optimize = value["orchestrator"]["operators"]["optimize"]["config"]
    optimize["timeout"] = 20
    optimize["session"].update(
        backend="recipe-offline",
        adapter=dict(module=__name__, name="RecipeSessionDriver"),
        driver=dict(env_names=["PYTHONPATH"]),
    )
    value["orchestrator"]["operators"]["gate"]["config"] = dict(strict=True)
    path = tmp_path / "recipe.yaml"
    path.write_text(yaml.safe_dump(value))
    with create_run(load_recipe(path), run_dir=tmp_path / "run") as run:
        binding = run._kernel.config["operators"]["optimize"]
        assert binding["name"] == "AgenticMutator" and binding["retry_safe"] is False
        assert not (tmp_path / "conversation").exists()
        assert not (tmp_path / "model.jsonl").exists()
        result = run.run()
        root = run.root_id
    assert result["reason"] == "attempt_limit"
    assert result["selected_version"] == root
    assert [row["terminal"]["event"]["status"] for row in result["attempts"]] == [
        "rejected_gate",
        "rejected_gate",
    ]
    candidates = [row["terminal"]["event"]["candidate"]["snapshot_id"] for row in result["attempts"]]
    assert len(set(candidates)) == 2
    checkpoint = read_json(session_directory(tmp_path) / "recipe-native.json")
    assert [row["attempt_id"] for row in checkpoint["history"]] == ["attempt-0", "attempt-1"]
    assert [row["parent_snapshot"] for row in checkpoint["history"]] == [root, root]
    assert [row["parent"] for row in checkpoint["history"]] == [(tmp_path / "seed/solver.py").read_text()] * 2
    assert '"outcome": "rejected_by_gate"' in checkpoint["history"][1]["prompt"]
    state = read_json(session_directory(tmp_path) / "session.json")
    assert state["status"] == "ready" and state["sequence"] == 2
    assert state["native_session_id"] == checkpoint["session_id"]
    with resume_run(tmp_path / "run") as run:
        assert run.run() == result
    assert len(read_json(session_directory(tmp_path) / "recipe-native.json")["history"]) == 2
    assert not (tmp_path / "model.jsonl").exists()


@pytest.mark.skipif(os.name != "posix", reason="Managed executor requires POSIX")
@pytest.mark.usefixtures("direct_evaluation")
def test_formal_ace_tally_and_curate_share_session_and_current_parent(recipe_config, tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(PROJECT))
    value = recipe_with_continuous_session(recipe_config, tmp_path)
    value["loop"].update(max_attempts=1, stage_timeout=40, total_timeout=180)
    value["orchestrator"].update(use="ace", config=dict(max_reflection_rounds=1, curator_frequency=1))
    del value["orchestrator"]["operators"]["gate"]
    del value["orchestrator"]["operators"]["select"]
    value["orchestrator"]["operators"]["rollout"] = dict(use="ace_task_stream_sampler")
    value["orchestrator"]["operators"]["diagnose"] = dict(
        use="ace_playbook_reflector",
        config=dict(
            components=dict(instruction=["solver.py"]),
            optimization_object=dict(kind="instruction", paths=["solver.py"]),
        ),
    )
    value["worker"] = dict(
        client=dict(module="tests.support.instruction_playbook_worker", name="OfflineModel"),
        provider="test",
        model_name="offline",
    )
    optimize = value["orchestrator"]["operators"]["optimize"]["config"]
    optimize["timeout"] = 20
    optimize["optimization_object"] = dict(kind="instruction", paths=["solver.py"])
    optimize["session"].update(
        backend="recipe-offline",
        adapter=dict(module=__name__, name="RecipeSessionDriver"),
        driver=dict(env_names=["PYTHONPATH"]),
    )
    path = tmp_path / "recipe.yaml"
    path.write_text(yaml.safe_dump(value))
    with create_run(load_recipe(path), run_dir=tmp_path / "run") as run:
        result = run.run()
        root = run.root_id
    checkpoint = read_json(session_directory(tmp_path) / "recipe-native.json")
    history = checkpoint["history"]
    assert [row["attempt_id"] for row in history] == ["attempt-0-tally", "attempt-0-curate"]
    original = (tmp_path / "seed/solver.py").read_text()
    assert [row["parent"] for row in history] == [original, original + "# offline candidate 1\n"]
    assert history[0]["parent_snapshot"] == root
    attempts = {attempt["attempt_id"]: attempt["terminal"]["event"] for attempt in result["attempts"]}
    tally = attempts["attempt-0-tally"]
    curate = attempts["attempt-0-curate"]
    assert tally["status"] == curate["status"] == "updated"
    assert tally["parent"]["snapshot_id"] == root
    assert tally["candidate"]["snapshot_id"] != root
    assert curate["parent"] == tally["candidate"]
    assert history[1]["parent_snapshot"] == tally["candidate"]["snapshot_id"]
    assert "ACE PHASE: tally" in history[0]["prompt"]
    assert "ACE PHASE: curate" in history[1]["prompt"]
    assert '"kind": "instruction", "paths": ["solver.py"]' in history[0]["prompt"]
    state = read_json(session_directory(tmp_path) / "session.json")
    assert state["status"] == "ready" and state["sequence"] == 2
    assert state["native_session_id"] == checkpoint["session_id"]
    with resume_run(tmp_path / "run") as run:
        assert run.run() == result
    assert read_json(session_directory(tmp_path) / "recipe-native.json")["history"] == history
    reflections = (tmp_path / "model.jsonl").read_text().splitlines()
    assert len(reflections) == 1 and "[ACE: reflect]" in reflections[0]


@pytest.mark.skipif(os.name != "posix", reason="Managed executor requires POSIX")
def test_same_role_and_attempt_use_distinct_call_keys_and_replay(tmp_path, recipe_config, monkeypatch):
    from corsi.contracts.models import DiagnosisReport
    from corsi.orchestration.runtime import OrchestrationRuntime

    monkeypatch.setenv("PYTHONPATH", str(PROJECT))
    recipe = recipe_with_continuous_session(recipe_config, tmp_path)
    binding = recipe["orchestrator"]["operators"]["optimize"]
    binding["use"] = "artifact_single_agent"
    binding["config"]["timeout"] = 20
    binding["config"]["session"].update(
        backend="recipe-offline",
        adapter=dict(module=__name__, name="RecipeSessionDriver"),
        driver=dict(env_names=["PYTHONPATH"]),
    )
    task = tmp_path / "seed/context/task.json"
    task.parent.mkdir()
    task.write_text(json.dumps(dict(agents=[
        dict(id="alpha", objective="Improve solver", editable=["solver.py"]),
        dict(id="beta", objective="Review solver", editable=["solver.py"]),
    ])))
    recipe["target"]["include"].append("context/task.json")
    recipe["scope"]["readonly"].append("context/task.json")
    path = tmp_path / "recipe.yaml"
    path.write_text(yaml.safe_dump(recipe))
    attempt = "attempt-0-agent-alpha"
    keys = ("role-alpha:edit-first", "role-alpha:edit-second")

    def calls(run):
        runtime = OrchestrationRuntime(run._kernel)
        return [
            runtime.edit(
                key,
                run.root_id,
                runtime.operator_spec("optimize"),
                request=DiagnosisReport(run.root_id, "Improve solver"),
                origin_parent_id=run.root_id,
                slot="optimize",
                config_override=dict(agent_id="alpha", num_agents=2, worker_session_attempt=attempt),
            )
            for key in keys
        ]

    directory = tmp_path / "run"
    with create_run(load_recipe(path), run_dir=directory) as run:
        OrchestrationRuntime(run._kernel).start(attempt, parent=run.root_id)
        results = calls(run)

    session = session_directory(tmp_path)
    checkpoint = read_json(session / "recipe-native.json")
    receipts = sorted(
        (read_json(path) for path in (session / "receipts").glob("*.json")),
        key=lambda receipt: receipt["sequence"],
    )
    assert [(r["call_key"], r["attempt_id"], r["sequence"]) for r in receipts] == [
        (keys[0], attempt, 1), (keys[1], attempt, 2),
    ]
    assert [r["resumed"] for r in receipts] == [False, True]
    assert {r["native_session_id"] for r in receipts} == {checkpoint["session_id"]}
    assert len(checkpoint["history"]) == 2
    with resume_run(directory) as run:
        assert calls(run) == results
    assert read_json(session / "recipe-native.json") == checkpoint
