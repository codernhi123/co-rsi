# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bind selection, archive, task and supervisor receipts to replayed grades."""

import copy
import json
from dataclasses import replace

import pytest

from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.adapters.benchmark.scienceworld import benchmark, data, simulator
from corsi.adapters.benchmark.scienceworld.benchmark import ScienceWorldBenchmark
from corsi.adapters.benchmark.scienceworld.environment import EPISODE
from corsi.contracts.benchmark import AdapterError, Task
from corsi.contracts.evaluation import ExecutionUncertain
from corsi.kernel.dispatch.worker import ProcessExecutor
from corsi.substrate.preparation import PreparationContext, ScoringContext
from tests.support.scienceworld import LabWorld
from tests.support.scienceworld import lab_world as lab_world


@pytest.fixture
def prepared(tmp_path, lab_world, monkeypatch):
    monkeypatch.setenv("CORSI_EXECUTION_ID", "grade-scienceworld")
    config = ScienceWorldBenchmark.resolve_config(lab_world, base_dir=tmp_path)
    raw = ScienceWorldBenchmark.prepare(config, PreparationContext(tmp_path, "run", "prep", None))
    restored = json.loads(encode(raw))
    context = ScoringContext(restored, config, directory=tmp_path, run_id="run", root_id="root")
    return restored, context, Task(**restored["tasks"][0])


def execution(tmp_path, task, actions, change=None, *, legacy=False):
    episode = simulator.Episode(LabWorld(), task.execution_input["environment"])
    episode.replay(actions)
    value = dict(episode.receipt(), identity=data.identity(task, "root"))
    if legacy:
        value.pop("trace")
        report = episode.report()
        report.pop("state_trace")
        value["replay_sha256"] = simulator.replay_digest(report)
    if change:
        value.update(change)
    raw = encode(value)
    path = tmp_path / "target-outputs" / "episode.json"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(raw)
    ref = dict(path="target-outputs/episode.json", sha256=digest(raw))
    return dict(
        status="completed", task_id=task.task_id, snapshot_id="root", content_id=task.content_id,
        repetition=task.repetition, answer="100 points!", payload={"score": 100},
        artifacts=[ref], result_artifacts={EPISODE: ref},
    )


def test_private_selection_is_bound_and_no_gold_is_published(tmp_path, prepared):
    archive, context, task = prepared
    assert archive["public_artifacts"] == []
    assert task.public_input == {"prompt": data.PROMPT}
    assert set(task.execution_input["environment"]) == {"family", "variation"}
    assert "boil" not in task.task_id
    ref, = archive["private_artifacts"]
    assert ref["path"].startswith("preparation/private/")
    assert json.loads(context.read_artifact(ref)) == data.selection(context.config)
    assert ScienceWorldBenchmark.create(archive, context)
    (tmp_path / ref["path"]).write_bytes(b"{}")
    with pytest.raises(ValueError, match="digest"):
        ScienceWorldBenchmark.create(archive, context)


@pytest.mark.parametrize("key", [
    "order", "variation", "split", "prompt", "public", "weight", "grader_id", "runtime_id",
    "grading", "grading_metering", "execution", "primary_metric",
])
def test_restored_archive_must_match_selection_order_and_conditions(prepared, key):
    original, context, _ = prepared
    archive = copy.deepcopy(original)
    if key == "order":
        archive["tasks"].reverse()
    elif key == "variation":
        archive["tasks"][0]["execution_input"]["environment"]["variation"] += 1
    elif key == "split":
        archive["tasks"][0]["split"] = "test"
    elif key == "prompt":
        archive["tasks"][0]["public_input"]["prompt"] = "leak"
    elif key == "public":
        archive["public_artifacts"] = archive["private_artifacts"]
    elif key == "weight":
        archive["conditions"]["metrics"]["score"]["failure_score"] = 100
    else:
        archive["conditions"][key] = {}
    with pytest.raises(ValueError, match="conditions"):
        ScienceWorldBenchmark.create(archive, context)


def test_restored_archive_rejects_changed_seed(prepared):
    archive, context, _ = prepared
    context.config["seed"] += 1
    with pytest.raises(ValueError, match="manifest"):
        ScienceWorldBenchmark.create(archive, context)


@pytest.mark.parametrize(("actions", "raw", "expected"), [
    ([], 0, 0), (["unknown"], 0, 0), (["heat sample"], 25, 25),
    (["heat sample", "break sample"], -100, 0), (["heat sample", "measure sample"], 100, 100),
])
def test_grade_uses_final_simulated_state_not_reward_or_claim(tmp_path, prepared, actions, raw, expected):
    archive, context, task = prepared
    task = replace(task, repetition=2)
    grader = ScienceWorldBenchmark.create(archive, context)
    scored = grader.grade(task, execution(tmp_path, task, actions), timeout=15)
    assert scored["scores"] == {"score": expected}
    artifact, = scored["artifacts"]
    evidence = json.loads((tmp_path / artifact["path"]).read_bytes())
    assert evidence["replay"]["raw_score"] == raw
    assert evidence["replay"]["steps"] == len(actions)
    assert evidence["identity"] == data.identity(task, "root")


@pytest.mark.parametrize("status", ["failed", "timeout", "cancelled"])
def test_incomplete_execution_is_not_a_valid_zero(tmp_path, prepared, status):
    archive, context, task = prepared
    grader = ScienceWorldBenchmark.create(archive, context)
    result = execution(tmp_path, task, [])
    with pytest.raises(AdapterError, match="did not complete"):
        grader.grade(task, dict(result, status=status), timeout=10)


@pytest.mark.parametrize(("field", "value"), [
    ("repetition", False), ("repetition", 2), ("snapshot_id", "other"),
    ("task_id", "other"), ("content_id", "other"), ("artifacts", []),
])
def test_grade_rejects_untrusted_result(tmp_path, prepared, field, value):
    archive, context, task = prepared
    grader = ScienceWorldBenchmark.create(archive, context)
    result = execution(tmp_path, task, [])
    with pytest.raises(AdapterError, match="evidence"):
        grader.grade(task, {**result, field: value}, timeout=10)


@pytest.mark.parametrize("change", [dict(split="test"), dict(public_input={}), dict(execution_input={})])
def test_grade_rejects_altered_task(tmp_path, prepared, change):
    archive, context, task = prepared
    grader = ScienceWorldBenchmark.create(archive, context)
    result = execution(tmp_path, task, [])
    with pytest.raises(AdapterError, match="evidence"):
        grader.grade(replace(task, **change), result, timeout=10)


def test_grade_rejects_replaced_receipt_file(tmp_path, prepared):
    archive, context, task = prepared
    grader = ScienceWorldBenchmark.create(archive, context)
    result = execution(tmp_path, task, [])
    (tmp_path / "target-outputs/episode.json").write_bytes(b'{"score":100}')
    with pytest.raises(AdapterError, match="evidence"):
        grader.grade(task, result, timeout=10)


@pytest.mark.parametrize("tamper", [
    dict(trace="a" * 64), dict(trace=None),
    dict(replay_sha256="a" * 64), dict(score=100), dict(actions=["heat sample"]), dict(identity={}), dict(actions=[None]),
])
def test_even_redigested_receipts_must_be_bound_and_replay_identically(tmp_path, prepared, tamper):
    archive, context, task = prepared
    grader = ScienceWorldBenchmark.create(archive, context)
    result = execution(tmp_path, task, [], tamper)
    with pytest.raises(AdapterError, match="evidence") as error:
        grader.grade(task, result, timeout=10)
    assert error.value.fatal


@pytest.mark.parametrize("timeout", [0, 0.001])
def test_replay_timeout_allows_retry_with_same_receipt(tmp_path, prepared, timeout):
    archive, context, task = prepared
    grader = ScienceWorldBenchmark.create(archive, context)
    result = execution(tmp_path, task, [])
    with pytest.raises(AdapterError) as error:
        grader.grade(task, result, timeout=timeout)
    assert isinstance(error.value.__cause__, TimeoutError)
    assert error.value.retryable and not error.value.fatal
    assert grader.grade(task, result, timeout=15)["scores"] == {"score": 0}


def test_short_worker_deadline_reserves_cleanup(monkeypatch):
    async def budget(python, request, timeout):
        return timeout

    monkeypatch.setenv("CORSI_EXECUTION_DEADLINE", "102")
    monkeypatch.setattr(benchmark.time, "time", lambda: 100)
    monkeypatch.setattr(benchmark, "run_simulator", budget)
    assert benchmark._replay("python", {}, 60) == 1.5
    assert benchmark._replay("python", {}, 1) == 0.75


def test_supervised_grade_returns_before_worker_timeout(tmp_path, prepared):
    archive, context, task = prepared
    slow = tmp_path / "slow"
    slow.write_text("#!/bin/sh\nexec sleep 30\n", encoding="utf-8")
    slow.chmod(0o700)
    config = dict(context.config, scienceworld_python=str(slow))
    archive["conditions"]["execution"]["workspace"]["config"]["python"] = str(slow)
    spec = dict(
        module=benchmark.__name__, name="ScienceWorldBenchmark", config=config, prepared=archive,
        runtime=dict(directory=str(tmp_path), run_id="run", root_id="root"),
    )
    result = ProcessExecutor(tmp_path / "executions").execute(
        "slow-grade", spec, "grade", [task, execution(tmp_path, task, [])], timeout=6, kwargs={"timeout": 60},
    )
    assert result["status"] == "failed" and result["retryable"] and not result["fatal"]
    assert result["reason"].endswith("ScienceWorld simulator replay timed out")


@pytest.mark.parametrize(("change", "legacy", "reject"), [
    ("text", False, False), ("taskDesc", False, True), ("score", False, True), ("moves", False, True),
    ("native_done", False, True), ("text", True, True), ("none", True, False), ("none", False, False),
])
def test_replay_audits_text_but_seals_each_state(tmp_path, prepared, monkeypatch, change, legacy, reject):
    archive, context, task = prepared
    grader = ScienceWorldBenchmark.create(archive, context)
    actions = ["wait"] * simulator.LIMIT if change == "native_done" else ["heat sample"]
    result = execution(tmp_path, task, actions, legacy=legacy)

    class AlternateWorld(LabWorld):
        def reset(self):
            observation, info = super().reset()
            if change == "text":
                return "A thermometer and a sample.", dict(info, inv="nothing")
            if change in ("taskDesc", "score", "moves"):
                info[change] = "different task" if change == "taskDesc" else 1
            return observation, info

        def step(self, command):
            observation, reward, done, info = super().step(command)
            if change == "native_done" and self.moves == simulator.LIMIT:
                done = True
            return observation, reward, done, info

    async def alternate(python, request, timeout):
        return simulator.Episode(AlternateWorld(), request["game"]).replay(request["actions"])

    monkeypatch.setattr(benchmark, "run_simulator", alternate)
    if reject:
        with pytest.raises(AdapterError) as error:
            grader.grade(task, result, timeout=10)
        assert error.value.fatal and str(error.value.__cause__) == "ScienceWorld replay diverged"
        return
    scored = grader.grade(task, result, timeout=10)
    assert scored["scores"] == {"score": 25}
    evidence = json.loads((tmp_path / scored["artifacts"][0]["path"]).read_bytes())
    assert evidence["verbatim_match"] is (change == "none")
    assert (evidence["original_trace"] == evidence["replay"]["trace"]) is (change == "none")


@pytest.mark.parametrize("change", [dict(trace=None), dict(trace="bad"), dict(state_trace=0), dict(state_trace="bad")])
def test_malformed_trace_is_not_a_text_difference(prepared, change):
    _, _, task = prepared
    report = simulator.Episode(LabWorld(), task.execution_input["environment"]).report()
    with pytest.raises(ValueError, match="Invalid ScienceWorld replay trace"):
        benchmark._score({**report, **change}, 0, simulator.replay_digest(report), report["trace"])


def test_replay_uncertainty_is_not_a_score(tmp_path, prepared, monkeypatch):
    archive, context, task = prepared

    async def uncertain(*args):
        raise ExecutionUncertain("still running")

    monkeypatch.setattr(benchmark, "run_simulator", uncertain)
    grader = ScienceWorldBenchmark.create(archive, context)
    with pytest.raises(ExecutionUncertain):
        grader.grade(task, execution(tmp_path, task, []), timeout=10)


@pytest.mark.parametrize("corruption", [
    dict(raw_score=75), dict(raw_score=True), dict(raw_score=101), dict(raw_score=-101), dict(raw_score=-100, done=False),
    dict(moves=1), dict(done=True),
    dict(moves=-1), dict(moves=101, done=False), dict(done=0), dict(steps=False), dict(steps=1),
])
def test_inconsistent_replay_is_a_facility_failure(tmp_path, prepared, monkeypatch, corruption):
    archive, context, task = prepared
    result = execution(tmp_path, task, [])
    replay = simulator.Episode(LabWorld(), task.execution_input["environment"]).replay([])

    async def corrupted(*args):
        return {**replay, **corruption}

    monkeypatch.setattr(benchmark, "run_simulator", corrupted)
    grader = ScienceWorldBenchmark.create(archive, context)
    with pytest.raises(AdapterError, match="replay failed") as error:
        grader.grade(task, result, timeout=10)
    assert error.value.fatal
    assert str(error.value.__cause__) == "ScienceWorld replay diverged"


@pytest.mark.parametrize(("steps", "change", "reason"), [
    (0, dict(steps=False), "Invalid ScienceWorld replay length"),
    (0, dict(steps=1), "Invalid ScienceWorld replay length"),
    (0, dict(raw_score=True), "Invalid ScienceWorld score"),
    (0, dict(raw_score=101), "Invalid ScienceWorld score"),
    (0, dict(raw_score=-101, done=True), "Invalid ScienceWorld score"),
    (0, dict(moves=False), "Missing ScienceWorld terminal state"),
    (0, dict(moves=-1), "Missing ScienceWorld terminal state"),
    (0, dict(done=0), "Missing ScienceWorld terminal state"),
    (0, dict(raw_score=-100), "Inconsistent ScienceWorld terminal state"),
    (0, dict(moves=simulator.LIMIT + 1), "Inconsistent ScienceWorld terminal state"),
    (simulator.LIMIT, dict(done=False), "Inconsistent ScienceWorld terminal state"),
])
def test_invalid_replay_with_matching_digest_is_fatal(tmp_path, prepared, monkeypatch, steps, change, reason):
    archive, context, task = prepared
    actions = ["unknown"] * steps
    report = simulator.Episode(LabWorld(), task.execution_input["environment"]).replay(actions)
    report.update(change)
    result = execution(tmp_path, task, actions, dict(replay_sha256=simulator.replay_digest(report)))

    async def invalid_report(*args):
        return report

    monkeypatch.setattr(benchmark, "run_simulator", invalid_report)
    grader = ScienceWorldBenchmark.create(archive, context)
    with pytest.raises(AdapterError, match="replay failed") as error:
        grader.grade(task, result, timeout=10)
    assert error.value.fatal
    assert str(error.value.__cause__) == reason
