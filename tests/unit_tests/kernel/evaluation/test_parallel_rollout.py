# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Use the existing Coordinator for generic rollout concurrency and recovery."""

import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from corsi.contracts.benchmark import AdapterError, Task
from corsi.kernel.dispatch.worker import ProcessExecutor
from corsi.kernel.evaluation.evaluator import Evaluator, Recovery
from corsi.kernel.evaluation.managed import ManagedEvaluation
from corsi.kernel.scheduling import Coordinator
from corsi.substrate.process.slots import resource_slot
from tests.support.benchmark import evaluation_prepared


class Facts(list):
    def __call__(self, fact):
        self.append(fact)

    def load(self, key):
        return list(self)


def setup(tmp_path, tasks):
    trace = str(tmp_path / "trace.jsonl")
    executor = ProcessExecutor(tmp_path / "executions")
    kernel = SimpleNamespace(executor=executor, stop_reason=lambda: None)
    coordinator = Coordinator(
        kernel,
        scheduling={"quotas": {"search": {"frontier": 8}, "compute": {"slots": 4}}},
    )
    executor.coordinator = coordinator
    target = dict(module=__name__, name="Target", config=dict(trace_path=trace))
    prepared = evaluation_prepared(Benchmark, tasks)
    benchmark = dict(
        module=__name__,
        name="Benchmark",
        config={},
        prepared=prepared,
        runtime=dict(directory=str(tmp_path), run_id="run", root_id="snapshot"),
    )
    runner = ManagedEvaluation(executor, target, benchmark)
    facts = Facts()
    evaluator = Evaluator(
        tuple(tasks),
        runner.target,
        runner.benchmark,
        facts,
        prepared=prepared,
        call_runner=runner,
        parallel_runner=coordinator.run_calls,
    )
    return evaluator, facts, trace, coordinator


def test_cooperative_execute_receives_snapshot_session(tmp_path, monkeypatch):
    task = Task("train", "train", "train", {"data": 1})
    evaluator, _, _, _ = setup(tmp_path, [task])
    runner = evaluator.call_runner
    session = {"session_id": "bound-session"}

    @contextmanager
    def bind_snapshot(snapshot_id, split):
        yield dict(session, snapshot_id=snapshot_id, split=split)

    monkeypatch.setattr(runner.target, "bind_snapshot", bind_snapshot, raising=False)
    with runner.bind_snapshot("candidate", "train"):
        steps = runner.iterate("execute", task, None, "candidate", 5, "physical-call")
        try:
            request = next(steps)
        finally:
            steps.close()
        assert request.args[1]["runtime"]["bound_session"] == dict(session, snapshot_id="candidate", split="train")
    assert runner._bound_session_spec is None


def peak(path):
    events = [json.loads(line) for line in Path(path).read_text().splitlines()]
    active = maximum = 0
    for event in sorted(events, key=lambda event: event["at"]):
        active += 1 if event["kind"] == "start" else -1
        maximum = max(maximum, active)
    return maximum, events


@pytest.mark.parametrize("kind,parallelism", [("numeric", 4), ("document", 2)])
def test_task_independent_parallelism_order_and_completed_reuse(tmp_path, kind, parallelism):
    count = parallelism + 1
    tasks = [
        Task(
            str(i),
            str(i),
            "val",
            dict(
                data=i if kind == "numeric" else "x" * i,
                rendezvous=parallelism if i < parallelism else None,
            ),
        )
        for i in range(count)
    ]
    evaluator, facts, trace, _ = setup(tmp_path, tasks)
    options = dict(
        run_id="run",
        evaluation_id="eval",
        snapshot_id="snapshot",
        split="val",
        parallelism=parallelism,
        recovery=Recovery(max_retries=0),
        total_timeout=90,
    )
    report = evaluator.evaluate(**options)
    assert report["complete"] and report["metrics"]["score"] == (count - 1) / 2
    assert [item["task_id"] for item in report["items"]] == [str(i) for i in range(count)]
    actual, events = peak(trace)
    assert actual == parallelism
    assert len([e for e in events if e["kind"] == "start"]) == count
    completion_order = [event["task"] for event in events if event["kind"] == "end"]
    assert completion_order.index("1") < completion_order.index("0")
    assert evaluator.evaluate(**options) == report
    assert peak(trace)[1] == events
    assert facts[0]["parallelism"] == parallelism


def test_fatal_rollout_cancels_and_reaps_inflight_peers(tmp_path):
    tasks = [Task(str(i), str(i), "val", dict(data=i, delay=0.3 if i == 0 else 15, fatal=i == 0)) for i in range(4)]
    evaluator, _, _, coordinator = setup(tmp_path, tasks)
    started = time.monotonic()
    report = evaluator.evaluate(
        run_id="run",
        evaluation_id="fatal",
        snapshot_id="s",
        split="val",
        parallelism=4,
        recovery=Recovery(max_retries=0),
        total_timeout=30,
    )
    # Completeness follows the current grading protocol; fatal transport is
    # recorded separately and the kernel rejects it before admission.
    assert len(report["items"]) == 4
    assert any(call.get("fatal") for item in report["items"] for call in item["calls"])
    assert any(item["status"] != "graded" for item in report["items"])
    assert time.monotonic() - started < 15
    assert not coordinator.executions
    results = list((tmp_path / "executions").rglob("result.json"))
    assert results


def test_shared_resource_slots_bound_unrelated_processes(tmp_path):
    trace = tmp_path / "slots.jsonl"
    processes = []
    script = f"from {__name__} import slot_job; import sys; slot_job(sys.argv[1],4,sys.argv[2],sys.argv[3])"
    for i in range(8):
        processes.append(
            subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    script,
                    str(tmp_path / "pool"),
                    str(trace),
                    ("formal-" if i % 2 else "local-") + str(i),
                ]
            )
        )
    try:
        for process in processes:
            assert process.wait(timeout=30) == 0
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait()
    actual, events = peak(trace)
    assert 1 < actual <= 4 and len(events) == 16


def test_rollout_and_optimize_limits_are_independent(tmp_path):
    from examples.werewolf_arena.src.managed import recipe
    from examples.werewolf_arena.src.seed import SEED

    config = recipe(SEED, optimizer_workers=8, rollout_workers=4)
    assert config["orchestrator"]["config"]["optimization_workers"] == 8
    assert config["orchestrator"]["config"]["rollout_workers"] == 4
    assert config["target"]["adapter"]["config"]["resource_slots"] == 4
    for agent in config["orchestrator"]["operators"]["optimize"]["config"]["role_agents"].values():
        assert agent["args"][agent["args"].index("--resource-slots") + 1] == "4"


def trace(path, kind, task):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(
            descriptor,
            (json.dumps(dict(kind=kind, task=task, at=time.monotonic())) + "\n").encode(),
        )
    finally:
        os.close(descriptor)


class Target:
    execution_timeout = 20

    def __init__(self, trace_path):
        self.trace_path = trace_path

    def execute(self, snapshot_id, task, *, timeout):
        trace(self.trace_path, "start", task.task_id)
        width = task.public_input.get("rendezvous")
        rendezvous = Path(self.trace_path).with_name("rendezvous")
        try:
            if width:
                rendezvous.mkdir(exist_ok=True)
                (rendezvous / ("ready-" + task.task_id)).touch()
                deadline = time.monotonic() + 10
                while len(list(rendezvous.glob("ready-*"))) < width or (
                    task.task_id == "0" and not (rendezvous / "first-finished").is_file()
                ):
                    if time.monotonic() >= deadline:
                        raise AssertionError("The expected rollout calls did not overlap")
                    time.sleep(0.01)
            else:
                time.sleep(task.public_input.get("delay", 0))
            if task.public_input.get("fatal"):
                raise AdapterError("controlled fatal", fatal=True)
            data = task.public_input["data"]
            # Same Target interface for unrelated scalar and document tasks.
            score = len(data) if isinstance(data, str) else data
            return dict(status="completed", output=score, elapsed=0.001)
        finally:
            trace(self.trace_path, "end", task.task_id)
            if width and task.task_id == "1":
                (rendezvous / "first-finished").touch()


class Benchmark:
    grading_timeout = 20
    grader_id, runtime_id = "generic-parallel-grader", "generic-task-runtime"
    metrics = dict(score=dict(unit="number", direction="maximize", aggregation="mean", zero_is_failure=True))
    failure_scores = dict(score=0.0)

    @classmethod
    def create(cls, prepared, context):
        return cls()

    def grade(self, task, output, *, timeout):
        return dict(scores=dict(score=float(output["payload"])), artifacts=[])


def slot_job(directory, capacity, path, label):
    with resource_slot(directory, capacity, deadline=time.monotonic() + 20):
        trace(path, "start", label)
        time.sleep(0.4)
        trace(path, "end", label)
