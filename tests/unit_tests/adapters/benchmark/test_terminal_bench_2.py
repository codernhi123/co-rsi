# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import json
from pathlib import Path

import pytest

from corsi.adapters.benchmark.registration import registration
from corsi.adapters.benchmark.terminal_bench.benchmark import TerminalBench2, binary_reward
from corsi.adapters.target.terminal_bench.harbor import HarborBridgeTarget
from corsi.contracts.benchmark import AdapterError, Task
from corsi.substrate.preparation import PreparationContext, ScoringContext
from corsi.substrate.storage.snapshot_store import FileRules, FileState, SnapshotStore, build_snapshot
from examples.terminal_bench import harbor_bridge

REVISION = "a" * 40


def prepared_case(tmp_path):
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "dataset": "terminal-bench@2.0", "revision": REVISION,
        "tasks": [{"task_id": "chess-best-move", "split": "train", "instruction": "Find a move."}],
    }))
    root = tmp_path / "run"
    prepared = TerminalBench2.prepare(
        TerminalBench2.resolve_config({"manifest": str(manifest)}, base_dir=tmp_path),
        PreparationContext(root, "run", "prepare", None),
    )
    row = prepared["tasks"][0]
    task = Task(row["task_id"], row["content_id"], row["split"], row["public_input"])
    context = ScoringContext(prepared, {}, directory=root, run_id="run", root_id="root")
    return root, prepared, task, context


def test_registered_and_prepared_with_pinned_identity(tmp_path):
    root, prepared, task, context = prepared_case(tmp_path)
    assert registration("terminal_bench_2").name == "TerminalBench2"
    assert task.public_input == {"prompt": "Find a move."}
    assert prepared["conditions"]["grading"]["revision"] == REVISION
    assert prepared["conditions"]["primary_metric"] == "resolved"
    assert TerminalBench2.create(prepared, context).revision == REVISION


@pytest.mark.parametrize("raw,expected", [
    (b"1\n", 1.0),
    (b"0", 0.0),
    (b'{"reward": 1}', 1.0),
    (b'{"reward": 0.0}', 0.0),
])
def test_official_reward_formats(raw, expected):
    assert binary_reward(raw) == expected


@pytest.mark.parametrize("raw", [b"", b"true", b"2", b'{"reward": true}', b'{"reward": 0.5}', b'{"other": 1}', b"NaN"])
def test_invalid_reward_rejected(raw):
    with pytest.raises(ValueError):
        binary_reward(raw)


def test_mock_harbor_bridge_round_trip_and_identity_rejection(tmp_path, monkeypatch):
    root, prepared, task, context = prepared_case(tmp_path)
    store = SnapshotStore(root, FileRules(lambda _: True, "test"))
    snapshot = store.save(build_snapshot({"skills/terminal/SKILL.md": FileState(b"general terminal skill")}))
    target = HarborBridgeTarget.from_runtime(
        {"bridge_command": str(tmp_path / "bridge"), "timeout": 30},
        {"directory": str(root), "run_id": "run", "conditions": prepared["conditions"]["execution"]},
    )

    def fake_bridge(request_path, output_dir, *, timeout):
        request = json.loads(Path(request_path).read_text())
        assert (Path(request["candidate_dir"]) / "skills/terminal/SKILL.md").read_bytes() == b"general terminal skill"
        assert request["revision"] == REVISION and timeout == 10
        identity_keys = ("dataset", "revision", "task_id", "content_id", "repetition", "snapshot_id", "status")
        trial = {key: request[key] for key in identity_keys}
        (output_dir / "trial.json").write_text(json.dumps(trial))
        (output_dir / "reward.txt").write_text("1\n")

    monkeypatch.setattr(target, "_run_bridge", fake_bridge)
    result = target.execute(snapshot.snapshot_id, task, timeout=10)
    scoring_result = dict(result, snapshot_id=snapshot.snapshot_id, task_id=task.task_id,
                          content_id=task.content_id, repetition=task.repetition,
                          payload=result["output"])
    scorer = TerminalBench2.create(prepared, context)
    assert scorer.grade(task, scoring_result, timeout=10)["scores"]["resolved"] == 1.0
    assert {"harbor_reward", "harbor_receipt"} == set(result["result_artifacts"])

    bad = dict(scoring_result, snapshot_id="b" * 64)
    with pytest.raises(AdapterError, match="receipt identity"):
        scorer.grade(task, bad, timeout=10)


def test_duplicate_task_and_wrong_version_rejected(tmp_path):
    manifest = tmp_path / "bad.json"
    row = {"task_id": "x", "split": "train", "instruction": "Do x"}
    manifest.write_text(json.dumps({"dataset": "terminal-bench@2.0", "revision": REVISION, "tasks": [row, row]}))
    with pytest.raises(ValueError, match="duplicate"):
        TerminalBench2.prepare(
            {"manifest": str(manifest)}, PreparationContext(tmp_path / "run", "run", "prepare", None),
        )
    manifest.write_text(json.dumps({"dataset": "terminal-bench@1.0", "revision": REVISION, "tasks": [row]}))
    with pytest.raises(ValueError, match="pinned"):
        TerminalBench2.prepare(
            {"manifest": str(manifest)}, PreparationContext(tmp_path / "run2", "run2", "prepare", None),
        )


def test_mirror_source_kind_propagates_to_target_and_receipt(tmp_path, monkeypatch):
    prepared_case(tmp_path)
    root = tmp_path / "mirror-run"
    manifest = tmp_path / "manifest.json"
    data = json.loads(manifest.read_text())
    data["source_kind"] = "hf-mirror"
    manifest.write_text(json.dumps(data))
    prepared = TerminalBench2.prepare({"manifest": str(manifest)}, PreparationContext(root, "run", "prepare-2", None))
    row = prepared["tasks"][0]
    task = Task(row["task_id"], row["content_id"], row["split"], row["public_input"])
    context = ScoringContext(prepared, {}, directory=root, run_id="run", root_id="root")
    store = SnapshotStore(root, FileRules(lambda _: True, "test"))
    snapshot = store.save(build_snapshot({"skills/terminal/SKILL.md": FileState(b"general skill")}))
    target = HarborBridgeTarget.from_runtime(
        {"bridge_command": str(tmp_path / "bridge"), "timeout": 30},
        {"directory": str(root), "run_id": "run", "conditions": prepared["conditions"]["execution"]},
    )

    def fake_bridge(request_path, output_dir, *, timeout):
        request = json.loads(Path(request_path).read_text())
        assert request["source_kind"] == "hf-mirror"
        keys = ("dataset", "source_kind", "revision", "task_id", "content_id", "repetition", "snapshot_id", "status")
        (output_dir / "trial.json").write_text(json.dumps({key: request[key] for key in keys}))
        (output_dir / "reward.txt").write_text("1\n")

    monkeypatch.setattr(target, "_run_bridge", fake_bridge)
    result = target.execute(snapshot.snapshot_id, task, timeout=10)
    scored = dict(result, snapshot_id=snapshot.snapshot_id, task_id=task.task_id,
                  content_id=task.content_id, repetition=task.repetition)
    assert TerminalBench2.create(prepared, context).grade(task, scored, timeout=10)["scores"]["resolved"] == 1
    assert target.source_kind == "hf-mirror"


def test_bridge_rejects_extra_candidate_and_wrong_source(tmp_path):
    candidate = tmp_path / "candidate"
    (candidate / "skills/terminal").mkdir(parents=True)
    (candidate / "skills/terminal/SKILL.md").write_text("General skill")
    output = tmp_path / "output"
    output.mkdir()
    request = dict(dataset=harbor_bridge.DATASET, source_kind=harbor_bridge.SOURCE_KIND,
                   revision=harbor_bridge.REVISION, task_id=harbor_bridge.TASK_ID,
                   content_id="a" * 64, repetition=0, snapshot_id="b" * 64,
                   status="completed", candidate_dir=str(candidate), output_dir=str(output), timeout=30)
    assert harbor_bridge._validate_request(request, output) == candidate / "skills/terminal"
    with pytest.raises(ValueError, match="source identity"):
        harbor_bridge._validate_request(dict(request, source_kind="upstream-git"), output)
    (candidate / "solution.txt").write_text("leak")
    with pytest.raises(ValueError, match="only the terminal Skill"):
        harbor_bridge._validate_request(request, output)


@pytest.mark.parametrize("inline_trials", [False, True])
def test_harbor_result_requires_order_and_raw_reward_parity(tmp_path, inline_trials):
    job_dir = tmp_path / "jobs" / "job"
    trial_dir = job_dir / "trial-1"
    verifier = trial_dir / "verifier"
    verifier.mkdir(parents=True)
    task_dir = tmp_path / harbor_bridge.TASK_ID
    task_dir.mkdir()
    skill_dir = tmp_path / "candidate/skills/terminal"
    skill_dir.mkdir(parents=True)
    trial = {
        "id": "trial-id", "trial_name": "trial-1", "task_name": harbor_bridge.TASK_ID,
        "task_id": {"path": str(task_dir)}, "exception_info": None, "reward_valid": True,
        "config": {"agent": {"name": "terminus-2", "model_name": "company/model", "skills": [str(skill_dir)]}},
        "agent_execution": {"finished_at": "2026-12-10T08:00:00Z"},
        "verifier": {"started_at": "2026-12-10T08:00:01Z"},
        "verifier_result": {"rewards": {"reward": 1}},
    }
    job = {"n_total_trials": 1, "stats": {"n_completed_trials": 1, "n_errored_trials": 0}}
    if inline_trials:
        job["trial_results"] = [trial]
    (job_dir / "result.json").write_text(json.dumps(job))
    (trial_dir / "result.json").write_text(json.dumps(trial))
    (verifier / "reward.txt").write_text("1\n")
    _, reward = harbor_bridge._validate_harbor_result(job_dir, task_dir, skill_dir, "terminus-2", "company/model")
    assert reward == b"1\n"
    (verifier / "reward.txt").write_text("0\n")
    with pytest.raises(ValueError, match="disagrees"):
        harbor_bridge._validate_harbor_result(job_dir, task_dir, skill_dir, "terminus-2", "company/model")
    (verifier / "reward.txt").write_text("1\n")
    extra_trial = job_dir / "unexpected-trial" / "result.json"
    extra_trial.parent.mkdir()
    extra_trial.write_text(json.dumps(trial))
    with pytest.raises(ValueError, match="exactly one trial"):
        harbor_bridge._validate_harbor_result(job_dir, task_dir, skill_dir, "terminus-2", "company/model")
    extra_trial.unlink()
    trial["verifier"]["started_at"] = "2026-12-10T07:59:59Z"
    (job_dir / "result.json").write_text(json.dumps(job))
    (trial_dir / "result.json").write_text(json.dumps(trial))
    with pytest.raises(ValueError, match="before Agent"):
        harbor_bridge._validate_harbor_result(job_dir, task_dir, skill_dir, "terminus-2", "company/model")


def test_bridge_run_publishes_only_checked_identity_and_raw_reward(tmp_path, monkeypatch):
    task_dir = tmp_path / harbor_bridge.TASK_ID
    task_dir.mkdir()
    candidate = tmp_path / "candidate"
    skill_dir = candidate / "skills/terminal"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("General skill")
    output = tmp_path / "output"
    output.mkdir()
    request = dict(dataset=harbor_bridge.DATASET, source_kind=harbor_bridge.SOURCE_KIND,
                   revision=harbor_bridge.REVISION, task_id=harbor_bridge.TASK_ID,
                   content_id="a" * 64, repetition=0, snapshot_id="b" * 64,
                   status="completed", candidate_dir=str(candidate), output_dir=str(output), timeout=30)
    request_path = output / "request.json"
    request_path.write_text(json.dumps(request))
    harbor = tmp_path / "harbor"
    harbor.write_text("#!/bin/sh\nexit 0\n")
    harbor.chmod(0o700)
    config = tmp_path / "bridge-config.json"
    config.write_text(json.dumps({"task_dir": str(task_dir), "jobs_dir": str(tmp_path / "jobs"),
                                  "harbor_executable": str(harbor), "agent": "terminus-2", "model": "company/model"}))
    monkeypatch.setenv("CORSI_TB2_BRIDGE_CONFIG", str(config))
    monkeypatch.setattr(harbor_bridge, "_validate_task", lambda path: None)
    monkeypatch.setattr(harbor_bridge, "_expected_content_id", lambda path: "a" * 64)
    raw_reward = tmp_path / "reward.txt"
    raw_reward.write_bytes(b"1\n")
    monkeypatch.setattr(harbor_bridge, "_validate_harbor_result", lambda *args: (raw_reward, raw_reward.read_bytes()))

    def fake_run(command, **kwargs):
        assert command[:2] == [str(harbor), "run"]
        assert command[command.index("-p") + 1] == str(task_dir)
        assert command[command.index("--skill") + 1] == str(skill_dir)
        assert command[command.index("-m") + 1] == "company/model"
        assert command[command.index("-n") + 1] == "1"
        assert kwargs["timeout"] == 30 and kwargs["check"] is True

    monkeypatch.setattr(harbor_bridge.subprocess, "run", fake_run)
    harbor_bridge.run(request_path, output)
    assert json.loads((output / "trial.json").read_text()) == {key: request[key] for key in harbor_bridge.IDENTITY}
    assert (output / "reward.txt").read_bytes() == b"1\n"
    assert not (output / "reward.json").exists()
