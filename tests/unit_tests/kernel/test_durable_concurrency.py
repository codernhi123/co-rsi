# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Frozen plans, full call terminals and real bounded executions."""

import hashlib
import json
import time
from concurrent.futures import CancelledError
from pathlib import Path

import pytest

from corsi.contracts.models import (
    DiagnosisReport,
    FileState,
    FilterInput,
    OpSpec,
    SelectInput,
    Selection,
    VersionSummary,
)
from corsi.kernel.scheduling import Coordinator
from corsi.orchestration.runtime import OrchestrationRuntime
from corsi.substrate.storage.snapshot_store import build_snapshot
from tests.unit_tests.kernel.durable_selection import items
from tests.unit_tests.kernel.runtime_scenarios import Target, make_kernel


def _select_specs(runtime, inputs, keys):
    spec = runtime.operator_spec("select")
    return [
        OpSpec(
            key=k,
            operator=spec,
            request=item["request"],
            slot="select",
            role="select",
            config_override=item["config_override"],
        )
        for item, k in zip(inputs, keys, strict=True)
    ]


def test_reverse_completion_replays_batch_in_plan_order_without_projection(tmp_path, monkeypatch):
    kernel, root = make_kernel(tmp_path, scheduling=dict(quotas=dict(search=dict(frontier=3), compute=dict(slots=2))))
    kernel.operators["select"] = dict(module=__name__, name="BarrierSelect")
    runtime = OrchestrationRuntime(kernel)
    inputs = items(runtime, root, tmp_path)
    second_execution = hashlib.sha256(b"run:select-1:0").hexdigest()
    wait_for = kernel.executor.directory / second_execution / "finished.json"
    inputs[0]["config_override"] = dict(inputs[0]["config_override"], wait_for=str(wait_for))
    parents = [
        kernel.snapshots.save(build_snapshot({"main.py": FileState(f"slot = {i}\n".encode())})) for i in range(3)
    ]
    for item, parent in zip(inputs, parents, strict=True):
        item["request"] = SelectInput(versions=(VersionSummary(parent.snapshot_id),))
    keys = [f"select-{i}" for i in range(3)]
    for k in keys:
        runtime.start(k)
    expected = dict(zip(keys, (parent.snapshot_id for parent in parents), strict=True))
    specs = _select_specs(runtime, inputs, keys)
    result = runtime.map_ops("round", specs, max_concurrency=3)
    assert [r.key for r in result] == keys
    assert all(not r.failed for r in result)
    assert {r.key: r.value.parent_id for r in result} == expected
    executions = [kernel.journal.get(f"{key}:execution:0")["execution"] for key in keys]
    assert executions[1]["ended_at"] < executions[0]["ended_at"]
    boundaries = sorted([(e["started_at"], 1) for e in executions] + [(e["ended_at"], -1) for e in executions])
    active = peak = 0
    for _, change in boundaries:
        active += change
        peak = max(peak, active)
    assert peak == 2
    batch = dict(keys=keys, statuses=["completed"] * len(keys))
    assert kernel.journal.get("batch:round:result") == batch
    before = kernel.archive.query(kind="call_result")
    assert len(before) == len(keys)
    reopened, _ = make_kernel(tmp_path, scheduling=dict(quotas=dict(search=dict(frontier=3), compute=dict(slots=2))))
    reopened.operators["select"] = kernel.operators["select"]

    def unexpected_dispatch(*args, **kwargs):
        pytest.fail("Reopening a completed batch dispatched an execution")

    monkeypatch.setattr(reopened.executor, "iterate", unexpected_dispatch)
    kernel = reopened
    runtime = OrchestrationRuntime(kernel)
    assert runtime.map_ops("round", specs) == result
    assert kernel.journal.get("batch:round:result") == batch
    assert kernel.archive.query(kind="call_result") == before
    assert not (kernel.archive.directory / "observability/consumers").exists()
    with pytest.raises(ValueError, match="identity conflict"):
        runtime.map_ops("round", list(reversed(specs)))


def test_waiting_filter_runs_with_pre_evaluated_minibatch(tmp_path):
    from corsi.substrate.telemetry.runtime_logging import run_log_scope

    kernel, root = make_kernel(tmp_path, scheduling=dict(quotas=dict(search=dict(frontier=1), compute=dict(slots=1))))
    runtime = OrchestrationRuntime(kernel)
    runtime.start("attempt-0")
    with run_log_scope(kernel.archive.directory, "run"):
        report = runtime.evaluate("baseline", root.snapshot_id, "train", "attempt-0")
        cand_snap, _receipt = runtime.edit(
            "mutation",
            root.snapshot_id,
            runtime.operator_spec("optimize"),
            request=DiagnosisReport(root.snapshot_id, "Improve"),
            origin_parent_id=root.snapshot_id,
            slot="optimize",
        )
        diff = runtime.state.diff(cand_snap.snapshot_id, against=root.snapshot_id).files
        result = runtime.compute(
            "filter",
            runtime.operator_spec("filter"),
            request=FilterInput(
                parent=runtime.view(root.snapshot_id),
                candidate=runtime.view(cand_snap.snapshot_id),
                diff=diff,
                rollout=report,
            ),
            target_snapshot_id=cand_snap.snapshot_id,
            slot="filter",
            role="filter",
        )
    assert result.accepted
    assert kernel.journal.get("call:filter:terminal")["status"] == "completed"


def test_inflight_usage_start_is_not_settled_as_unknown(tmp_path):
    import hashlib
    from types import SimpleNamespace

    from corsi.kernel.dispatch.worker import publish
    from corsi.kernel.dispatch.worker_model import collect_usage

    kernel, _ = make_kernel(tmp_path, token_limit=100)
    execution_id = "run:still-running:0"
    directory = kernel.executor.directory / hashlib.sha256(execution_id.encode()).hexdigest()
    (directory / "usage-starts").mkdir(parents=True)
    publish(
        directory / "usage-starts/call.json",
        dict(call_id="model-call", context=dict(run_id="run"), provider="test", model="test"),
    )
    kernel.coordinator.executions.append(SimpleNamespace(request=SimpleNamespace(args=(execution_id,)), done=False))
    collect_usage(kernel.executor, kernel.archive, kernel.meter)
    assert not kernel.archive.query(kind="usage_recorded")
    assert kernel.meter.summary()["known_calls"] == 0


def test_settled_budget_stops_next_dispatch_and_drains_admitted_calls(tmp_path):
    from corsi.substrate.metering.llm_meter import BudgetExhausted, CallContext

    kernel, root = make_kernel(
        tmp_path, scheduling=dict(quotas=dict(search=dict(frontier=3), compute=dict(slots=2))), token_limit=1
    )
    runtime = OrchestrationRuntime(kernel)
    inputs = items(runtime, root, tmp_path)
    keys = [f"budget-{i}" for i in range(3)]
    pending = [
        runtime.submit_compute(
            keys[i],
            runtime.operator_spec("select"),
            request=inputs[i]["request"],
            slot="select",
            role="select",
            config_override=inputs[i]["config_override"],
        )
        for i in range(2)
    ]
    while pending:
        handle = runtime.wait_any(pending)
        pending.remove(handle)
        assert not handle.result().failed
        kernel.meter.record(
            handle.key,
            CallContext(run_id="run", purpose="worker_usage", stage="select"),
            dict(input_tokens=3, output_tokens=2),
            provider="test",
            model="test",
        )
    with pytest.raises(BudgetExhausted):
        runtime.compute(
            keys[2],
            runtime.operator_spec("select"),
            request=inputs[2]["request"],
            slot="select",
            role="select",
            config_override=inputs[2]["config_override"],
        )
    assert kernel.journal.get("budget-2:execution:0") is None
    assert kernel.journal.get("call:budget-0:terminal")["status"] == "completed"
    assert kernel.journal.get("call:budget-1:terminal")["status"] == "completed"
    assert kernel.meter.summary()["known_tokens"] == 10
    assert len(kernel.archive.query(kind="usage_recorded")) == 2
    assert not kernel.coordinator.executions


def test_cancel_stops_queued_work_and_confirms_inflight_cleanup(tmp_path):
    from corsi.substrate.metering.llm_meter import BudgetExhausted

    kernel, root = make_kernel(
        tmp_path,
        scheduling=dict(quotas=dict(search=dict(frontier=3), compute=dict(slots=2))),
        cancelled=lambda: (tmp_path / "started-0").exists(),
    )
    kernel.operators["select"] = dict(module=__name__, name="BarrierSelect")
    runtime = OrchestrationRuntime(kernel)
    inputs = items(runtime, root, tmp_path)
    # Keep both worker slots occupied until the first worker signals cancellation.
    barrier = str(tmp_path / "never-released")
    for item in inputs[:2]:
        item["config_override"] = dict(item["config_override"], wait_for=barrier)
    keys = [f"cancel-{i}" for i in range(3)]
    specs = _select_specs(runtime, inputs, keys)
    with pytest.raises(BudgetExhausted):
        runtime.map_ops("cancel", specs, max_concurrency=3)
    assert not (tmp_path / "started-2").exists()
    assert kernel.journal.get("cancel-2:execution:0") is None
    kernel.executor.reconcile()
    first_execution = hashlib.sha256(b"run:cancel-0:0").hexdigest()
    finished = json.loads((kernel.executor.directory / first_execution / "finished.json").read_bytes())
    assert finished["status"] == "cancelled"
    assert finished["termination"]["confirmed"] and not finished["termination"]["residual"]
    assert not kernel.coordinator.executions


def test_multiple_rollouts_share_the_same_execution_quota(tmp_path):
    from tests.unit_tests.kernel.concurrency_controls import rollout_kernel

    kernel, root = rollout_kernel(tmp_path)
    runtime = OrchestrationRuntime(kernel)
    runtime.start("attempt-0")
    keys = ("rollout-0", "rollout-1")
    stream = runtime.work_stream(
        "rollouts",
        [
            dict(
                kind="rollout",
                key=k,
                snapshot_id=root.snapshot_id,
                task_ids=("train", "train-2"),
                attempt="attempt-0",
            )
            for k in keys
        ],
    )
    completed = {}
    while stream.pending:
        for row in stream.wait_completed():
            completed[row.key] = row.value
        stream.commit()
    assert set(completed) == set(keys)
    assert all(batch.report["complete"] for batch in completed.values())
    assert [completed[k].report["evaluation_id"] for k in keys] == [stream.managed_key(k) for k in keys]
    intervals = []
    for directory in kernel.executor.directory.iterdir():
        owner = json.loads((directory / "owner.json").read_bytes())
        end = json.loads((directory / "finished.json").read_bytes())
        intervals.extend(((owner["started_at"], 1), (end["ended_at"], -1)))
    active = peak = 0
    for _, change in sorted(intervals):
        active += change
        peak = max(peak, active)
    assert peak == 2


class BarrierSelect:
    def select(self, versions, history, ctx):
        directory = Path(ctx.config["directory"])
        slot = ctx.config["slot"]
        (directory / f"started-{slot}").touch()
        if wait_for := ctx.config.get("wait_for"):
            until = time.monotonic() + 30
            while not Path(wait_for).exists():
                if time.monotonic() > until:
                    raise TimeoutError(f"Barrier was not released: {wait_for}")
                time.sleep(0.01)
        return Selection(versions[0].snapshot_id)

    def run(self, request, ctx):
        return self.select(request.versions, request.history, ctx)


def test_wait_any_starts_successor_before_blocked_sibling_finishes(tmp_path):
    kernel, root = make_kernel(tmp_path, scheduling=dict(quotas=dict(search=dict(frontier=2), compute=dict(slots=2))))
    kernel.operators["select"] = dict(module=__name__, name="BarrierSelect")
    runtime = OrchestrationRuntime(kernel)
    inputs = items(runtime, root, tmp_path, count=4)
    for index, barrier in ((0, "started-1"), (1, "started-2")):
        inputs[index]["config_override"] = dict(inputs[index]["config_override"], wait_for=str(tmp_path / barrier))

    operator = runtime.operator_spec("select")
    first = runtime.submit_compute(
        "A", operator, request=inputs[0]["request"], slot="select", role="select",
        config_override=inputs[0]["config_override"],
    )
    blocked = runtime.submit_compute(
        "B", operator, request=inputs[1]["request"], slot="select", role="select",
        config_override=inputs[1]["config_override"],
    )
    assert runtime.wait_any((blocked, first)) is first
    assert not blocked.done() and (tmp_path / "started-1").exists()
    assert first.result().value.parent_id == root.snapshot_id

    queued = runtime.submit_compute(
        "discard", operator, request=inputs[3]["request"], slot="select", role="select",
        config_override=inputs[3]["config_override"],
    )
    assert runtime.cancel(queued)
    with pytest.raises(CancelledError):
        queued.result()
    assert kernel.journal.get("call:discard:terminal") is None

    successor = runtime.submit_compute(
        "C", operator, request=inputs[2]["request"], slot="select", role="select",
        config_override=inputs[2]["config_override"],
    )
    assert not runtime.wait_any((successor,)).result().failed
    assert not runtime.wait_any((blocked,)).result().failed
    assert (tmp_path / "started-2").exists()
    assert not (tmp_path / "started-3").exists()
    assert not kernel.coordinator.executions


def test_cancel_running_handle_waits_for_supervisor_terminal(tmp_path):
    kernel, root = make_kernel(tmp_path, scheduling=dict(quotas=dict(search=dict(frontier=2), compute=dict(slots=2))))
    kernel.operators["select"] = dict(module=__name__, name="BarrierSelect")
    runtime = OrchestrationRuntime(kernel)
    first, other = items(runtime, root, tmp_path, count=2)
    for item, barrier in ((first, "started-1"), (other, "never-released")):
        item["config_override"] = dict(item["config_override"], wait_for=str(tmp_path / barrier))
    operator = runtime.operator_spec("select")
    ready = runtime.submit_compute(
        "ready", operator, request=first["request"], slot="select", role="select",
        config_override=first["config_override"],
    )
    running = runtime.submit_compute(
        "running", operator, request=other["request"], slot="select", role="select",
        config_override=other["config_override"],
    )
    assert runtime.wait_any((ready, running)) is ready
    assert runtime.cancel(running)
    assert not running.done()
    with pytest.raises(CancelledError):
        runtime.wait_any((running,)).result()
    execution = kernel.journal.get("running:execution:0")
    assert execution["cancelled"]
    assert not kernel.coordinator.executions
    assert not runtime.cancel(running)


def test_cancel_admitted_call_before_worker_dispatch(tmp_path):
    kernel, root = make_kernel(tmp_path, scheduling=dict(quotas=dict(search=dict(frontier=2), compute=dict(slots=1))))
    runtime = OrchestrationRuntime(kernel)
    operator = runtime.operator_spec("select")
    first, second = items(runtime, root, tmp_path, count=2)
    ready = runtime.submit_compute(
        "ready", operator, request=first["request"], slot="select", role="select",
        config_override=first["config_override"],
    )
    waiting = runtime.submit_compute(
        "waiting", operator, request=second["request"], slot="select", role="select",
        config_override=second["config_override"],
    )

    assert runtime.wait_any((ready, waiting)) is ready
    assert kernel.journal.get("waiting:start:0") is not None
    assert runtime.cancel(waiting)
    with pytest.raises(CancelledError):
        runtime.wait_any((waiting,)).result()
    execution = kernel.journal.get("waiting:execution:0")
    assert execution["cancelled"] and execution["reason"] == "cancelled before dispatch"
    identity = hashlib.sha256(b"run:waiting:0").hexdigest()
    assert not (kernel.executor.directory / identity / "owner.json").exists()


def test_two_submitted_evaluations_finish_multiple_episodes_at_capacity_one(tmp_path):
    from tests.unit_tests.kernel.concurrency_controls import rollout_kernel

    kernel, root = rollout_kernel(tmp_path)
    kernel.coordinator.search_limit = kernel.coordinator.compute_limit = 1
    runtime = OrchestrationRuntime(kernel)
    pending = [runtime.submit_evaluation(key, root.snapshot_id, "train", parallelism=1) for key in ("first", "second")]
    reports = {}
    while pending:
        handle = runtime.wait_any(pending)
        pending.remove(handle)
        reports[handle.key] = handle.result().value
    assert set(reports) == {"first", "second"}
    for key, report in reports.items():
        assert report["evaluation_id"] == key
        assert report["complete"] and len(report["items"]) == 2
        assert runtime.evaluation_report(key) == report


class BarrierTarget(Target):
    execution_timeout = 30

    def execute(self, snapshot_id, task, *, timeout):
        b_started = self.log.parent / "evaluation-B-started"
        if task.task_id == "train-2":
            b_started.touch()
            barrier = self.log.parent / "started-0"
        else:
            barrier = b_started
        until = time.monotonic() + timeout
        while not barrier.exists():
            if time.monotonic() >= until:
                raise TimeoutError(f"Evaluation barrier was not released: {barrier}")
            time.sleep(0.01)
        return super().execute(snapshot_id, task, timeout=timeout)


def test_default_evaluation_delivers_before_blocked_evaluation(tmp_path):
    from tests.unit_tests.kernel.concurrency_controls import rollout_kernel

    kernel, root = rollout_kernel(tmp_path)
    kernel.target = dict(kernel.target, module=__name__, name="BarrierTarget")
    kernel.operators["select"] = dict(module=__name__, name="BarrierSelect")
    runtime = OrchestrationRuntime(kernel)
    (item,) = items(runtime, root, tmp_path, count=1)
    first = runtime.submit_evaluation("A", root.snapshot_id, "train", task_ids=("train",))
    blocked = runtime.submit_evaluation("B", root.snapshot_id, "train", task_ids=("train-2",))
    assert runtime.wait_any((first, blocked)) is first
    assert first.result().value["complete"]
    assert (tmp_path / "evaluation-B-started").exists()
    assert not blocked.done()

    successor = runtime.submit_compute(
        "C", runtime.operator_spec("select"), request=item["request"], slot="select", role="select",
        config_override=item["config_override"],
    )
    assert not runtime.wait_any((successor,)).result().failed
    assert runtime.wait_any((blocked,)).result().value["complete"]


def test_pending_submission_prevents_publishing_run_terminal(tmp_path):
    kernel, root = make_kernel(tmp_path)
    runtime = OrchestrationRuntime(kernel)
    (item,) = items(runtime, root, tmp_path, count=1)
    handle = runtime.submit_compute(
        "pending", runtime.operator_spec("select"), request=item["request"], slot="select", role="select",
        config_override=item["config_override"],
    )
    with pytest.raises(ValueError, match="outstanding managed handles"):
        runtime.finish_selected("done", [], None)
    assert kernel.journal.get("run:finished") is None
    assert runtime.cancel(handle)
    result = runtime.finish_selected("done", [], None)
    assert result["status"] == "stopped"


def test_completed_handles_keep_completion_order_and_run_ownership():
    coordinator, other_run = Coordinator(None), Coordinator(None)
    first = coordinator.submit("shared", lambda: iter(()))
    second = coordinator.submit("second", lambda: iter(()))
    foreign = other_run.submit("shared", lambda: iter(()))
    with pytest.raises(RuntimeError, match="still pending"):
        first.result()

    assert coordinator.cancel(second)
    assert coordinator.wait_any((first,)) is first
    assert coordinator.wait_completed((first, second)) == (second, first)
    assert first.result() is None
    assert not coordinator.cancel(first)
    with pytest.raises(CancelledError):
        second.result()

    assert other_run.wait_any((foreign,)) is foreign
    with pytest.raises(ValueError, match="handle from this run"):
        coordinator.wait_completed((first, foreign))
    with pytest.raises(ValueError, match="handle from this run"):
        coordinator.cancel(foreign)


def test_close_failure_does_not_skip_another_execution():
    from types import SimpleNamespace

    from corsi.kernel.scheduling import ExecutionRequest

    closed = []

    def iterate(execution_id, **options):
        try:
            yield
        finally:
            closed.append(execution_id)
            if execution_id == "first":
                raise TimeoutError("Supervisor termination was not confirmed")

    def steps(key):
        yield ExecutionRequest((key,), {})

    kernel = SimpleNamespace(stop_reason=lambda: None, executor=SimpleNamespace(iterate=iterate))
    coordinator = Coordinator(kernel, scheduling={"quotas": {"search": {"frontier": 2}, "compute": {"slots": 2}}})
    first = coordinator.submit("first", lambda: steps("first"))
    second = coordinator.submit("second", lambda: steps("second"))
    coordinator.tick()
    coordinator.tick()

    with pytest.raises(TimeoutError, match="termination was not confirmed"):
        coordinator.close()
    assert closed == ["first", "second"]
    with pytest.raises(TimeoutError):
        first.result()
    with pytest.raises(CancelledError):
        second.result()


def test_submitted_rollout_finishes_nested_episodes_at_capacity_one(tmp_path):
    from tests.unit_tests.kernel.concurrency_controls import rollout_kernel

    kernel, root = rollout_kernel(tmp_path)
    kernel.coordinator.search_limit = kernel.coordinator.compute_limit = 1
    runtime = OrchestrationRuntime(kernel)
    runtime.start("attempt-0")
    batch = runtime.rollout("async-rollout", root.snapshot_id, task_ids=("train", "train-2"), attempt="attempt-0")
    assert batch.report["complete"] and len(batch.report["items"]) == 2
    assert runtime.evaluation_report("async-rollout") == batch.report
