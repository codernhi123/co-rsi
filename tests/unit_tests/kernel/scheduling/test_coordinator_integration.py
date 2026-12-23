# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Integration tests verifying Coordinator lifecycle, 4-D quotas, AIMD, RetryPolicy, and Kernel wiring."""

from __future__ import annotations

import threading
import time
from concurrent.futures import CancelledError
from pathlib import Path

import pytest

from corsi.adapters.shared.resource_probes import AscendNpuProbe
from corsi.contracts.benchmark import AdapterError, Task
from corsi.kernel.dispatch.worker import ExecutionFailed
from corsi.kernel.evaluation.evaluator import Evaluator, Recovery
from corsi.kernel.evaluation.managed import ManagedEvaluation
from corsi.kernel.scheduling import (
    CallBatch,
    CancelToken,
    ClockBudget,
    Coordinator,
    ExecutionRequest,
    ExecutionStage,
    InfeasibleRequestError,
    RetryPolicy,
    build_run_quota_scope,
    resolve_scheduling_config,
)
from corsi.substrate.execution import ExecutionDriver, ExecutionHandle
from corsi.substrate.leasing import ResourceRequest, SqliteLedger, SqliteResourceLeaseManager
from tests.support.benchmark import evaluation_prepared


class FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, delta: float) -> float:
        self.now += delta
        return self.now


class ScriptedDriver(ExecutionDriver):
    driver_type = "scripted"

    def __init__(self) -> None:
        self.launched: list[dict] = []
        self.drained: list[str] = []
        self.killed: list[str] = []
        self.alive_map: dict[str, bool] = {}
        self.clean = True
        self.raise_on_launch: BaseException | None = None

    def launch(self, spec):
        if self.raise_on_launch is not None:
            raise self.raise_on_launch
        self.launched.append(dict(spec))
        eid = str(spec["execution_id"])
        self.alive_map.setdefault(eid, True)
        return ExecutionHandle(execution_id=eid, driver_type=self.driver_type, lease_generation=1, remote_ref=eid)

    def poll(self, handle):
        alive = self.alive_map.get(handle.execution_id, False)
        return {"status": "running" if alive else "completed", "alive": alive, "returncode": 0 if not alive else None}

    def is_alive(self, handle) -> bool:
        return self.alive_map.get(handle.execution_id, False)

    def fetch_artifacts(self, handle, dest_dir: str):
        return {"artifacts": []}

    def drain(self, handle, grace_sec: float) -> bool:
        self.drained.append(handle.execution_id)
        self.alive_map[handle.execution_id] = False
        return True

    def force_kill(self, handle) -> None:
        self.killed.append(handle.execution_id)
        self.alive_map[handle.execution_id] = False

    def verify_clean(self, handle) -> bool:
        return self.clean


def test_coordinator_active_dual_clock_working_timeout_and_suspend_pause() -> None:
    clock = FakeClock(10.0)
    driver = ScriptedDriver()
    budget = ClockBudget(working_timeout_sec=5.0, wall_timeout_sec=30.0, teardown_timeout_sec=2.0)
    coord = Coordinator(None, clock_budget=budget, clock=clock)

    def step():
        rep = yield ExecutionRequest(("exec-clk",), {"clock_budget": budget}, driver=driver)
        return rep

    handle = coord.submit("clk", step)
    coord.tick()
    coord.tick()
    assert len(coord.executions) == 1
    work = coord.executions[0]
    assert work.lifecycle is not None and work.lifecycle.stage == ExecutionStage.RUNNING

    clock.advance(3.0)
    coord.tick()
    assert not handle.done()

    # Suspend for 12s -> working clock must stay paused at 3s!
    coord.suspend_execution("exec-clk", "compute_quota")
    clock.advance(12.0)
    coord.tick()
    assert not handle.done()
    assert work.lifecycle.clock.working_elapsed == pytest.approx(3.0)

    # Resume and advance 2.5s -> working elapsed = 5.5s > 5s -> active _enforce_timeout drains & TimedOut!
    coord.resume_execution("exec-clk")
    clock.advance(2.5)
    coord.tick()
    assert "exec-clk" in driver.drained
    assert work.lifecycle.stage == ExecutionStage.TIMED_OUT
    assert handle.done() and handle.result()["timed_out"] is True
    assert handle.result()["timeout_cause"] == "working_limit"


def test_coordinator_active_model_endpoint_aimd_isolates_worker_and_target() -> None:
    clock = FakeClock(50.0)
    coord = Coordinator(
        None,
        scheduling={
            "quotas": {
                "search": {"frontier": 4},
                "model": {"worker_limit": 2, "target_limit": 2, "aimd_enabled": True, "base_backoff_sec": 5.0},
                "compute": {"slots": 4},
            }
        },
        clock=clock,
    )

    def _mock_exec(status_code: int):
        class _OneShotDriver(ScriptedDriver):
            def poll(self, handle):
                if status_code == 429:
                    return {"status": "failed", "alive": False, "http_status": 429, "rate_limited": True}
                return {"status": "completed", "alive": False, "returncode": 0}

        return _OneShotDriver()

    # Worker receives 429 -> enters 5s backoff.
    ep_worker = ("openai", "https://ep/v1", "worker")
    ep_target = ("openai", "https://ep/v1", "target")
    h_w1 = coord.submit(
        "w1", lambda: (yield ExecutionRequest(("e-w1",), {"model_endpoint": ep_worker}, driver=_mock_exec(429)))
    )
    while not h_w1.done():
        coord.tick()
    assert h_w1.result()["rate_limited"] is True

    # Worker w2 stays queued due to model_rate_limit, while target t1 on SAME URL runs immediately!
    h_w2 = coord.submit(
        "w2", lambda: (yield ExecutionRequest(("e-w2",), {"model_endpoint": ep_worker}, driver=_mock_exec(200)))
    )
    h_t1 = coord.submit(
        "t1", lambda: (yield ExecutionRequest(("e-t1",), {"model_endpoint": ep_target}, driver=_mock_exec(200)))
    )
    for _ in range(3):
        coord.tick()
    assert h_t1.done() and h_t1.result()["status"] == "completed"
    assert not h_w2.done()
    assert coord.lifecycles["e-w2"].wait_reason == "model_rate_limit"

    # At +1.0s (< 5.0s base_backoff_sec), w2 MUST still be blocked!
    clock.advance(1.0)
    for _ in range(3):
        coord.tick()
    assert not h_w2.done()
    assert coord.lifecycles["e-w2"].wait_reason == "model_rate_limit"

    # Advance past 5.0s backoff (+4.1s -> total +5.1s) -> w2 dispatches and completes cleanly.
    clock.advance(4.1)
    while not h_w2.done():
        coord.tick()
    assert h_w2.result()["status"] == "completed"


def test_coordinator_active_exclusive_resource_quota_busy_infeasible_and_quarantine(tmp_path: Path) -> None:
    single_card_free = """
| 0 | Ascend950DT | OK | 500 60 0 / 0 |
|   |             | NA | 0 0 / 0 100 / 86016 |
"""
    single_card_dirty = """
| 0 | Ascend950DT | OK | 500 60 0 / 0 |
|   |             | NA | 80 0 / 0 50000 / 86016 |
| 0 | 99999 | rogue_proc | 40000 |
"""
    table = [single_card_free]
    probe = AscendNpuProbe(runner=lambda: table[0], uid_lookup=lambda pid: 99999)
    ledger = SqliteLedger(tmp_path / "coord-lease.sqlite3")
    manager = SqliteResourceLeaseManager(ledger, probes={"ascend_npu": probe})
    cfg = resolve_scheduling_config(
        {"quotas": {"search": {"frontier": 4}, "compute": {"slots": 4}, "exclusive": {"devices": ["0"]}}}
    )
    scope = build_run_quota_scope("run-excl", cfg, lease_manager=manager, probes={"ascend_npu": probe})
    coord = Coordinator(None, quota_scope=scope, ledger=ledger)

    # 1. Infeasible request (2 cards when only 1 card exists) fails fast before queue.
    req_2 = ExecutionRequest(
        ("e-infeasible",), {"resource_request": ResourceRequest(domain="ascend_npu", count=2)}, driver=ScriptedDriver()
    )
    h_inf = coord.submit("inf", lambda: (yield req_2))
    while not h_inf.done():
        coord.tick()
    with pytest.raises(InfeasibleRequestError):
        h_inf.result()
    assert coord.lifecycles["e-infeasible"].stage == ExecutionStage.FAILED

    # 2. Lease busy blocks second execution until first exits cleanly.
    driver = ScriptedDriver()
    req_1 = ExecutionRequest(
        ("e-1",), {"resource_request": ResourceRequest(domain="ascend_npu", count=1)}, driver=driver
    )
    req_2b = ExecutionRequest(
        ("e-2",), {"resource_request": ResourceRequest(domain="ascend_npu", count=1)}, driver=driver
    )
    h1 = coord.submit("ok-1", lambda: (yield req_1))
    h2 = coord.submit("ok-2", lambda: (yield req_2b))
    coord.tick()
    coord.tick()
    assert len(driver.launched) == 1
    assert driver.launched[0]["env"]["CORSI_ASSIGNED_DEVICES"] == "0"
    assert not h2.done() and coord.lifecycles["e-2"].wait_reason == "resource_lease_busy"

    driver.alive_map["e-1"] = False
    driver.alive_map["e-2"] = False
    while not (h1.done() and h2.done()):
        coord.tick()
    assert coord.lifecycles["e-1"].stage == ExecutionStage.COMPLETED
    assert coord.lifecycles["e-2"].stage == ExecutionStage.COMPLETED

    # 3. Foreign residual process on release triggers VerifyingRelease -> Quarantined!
    driver_dirty = ScriptedDriver()
    req_dirty = ExecutionRequest(
        ("e-dirty",), {"resource_request": ResourceRequest(domain="ascend_npu", count=1)}, driver=driver_dirty
    )
    h3 = coord.submit("dirty", lambda: (yield req_dirty))
    coord.tick()
    coord.tick()
    table[0] = single_card_dirty
    driver_dirty.alive_map["e-dirty"] = False
    while not h3.done():
        coord.tick()
    assert coord.lifecycles["e-dirty"].stage == ExecutionStage.QUARANTINED
    ledger.close()


def test_coordinator_syncs_request_timeout_and_deadline_with_dual_clock() -> None:
    import time as _time

    coord = Coordinator(None)
    budget_900 = coord._resolve_request_clock_budget(ExecutionRequest(("r900",), {"timeout": 900}))
    assert budget_900.working_timeout_sec == 900.0
    assert budget_900.wall_timeout_sec >= 900.0

    budget_30 = coord._resolve_request_clock_budget(ExecutionRequest(("r30",), {"timeout": 30}))
    assert budget_30.working_timeout_sec == 30.0

    budget_dl = coord._resolve_request_clock_budget(
        ExecutionRequest(("rdl",), {"timeout": 900, "deadline": _time.time() + 12.0})
    )
    assert budget_dl.wall_timeout_sec <= 12.5
    assert budget_dl.working_timeout_sec is not None and budget_dl.working_timeout_sec <= 12.5

    explicit_coord = Coordinator(
        None,
        scheduling={"clock_budget": {"working_timeout_sec": 60.0, "wall_timeout_sec": 120.0}},
    )
    capped = explicit_coord._resolve_request_clock_budget(ExecutionRequest(("rcap",), {"timeout": 900}))
    assert capped.working_timeout_sec == 60.0
    assert capped.wall_timeout_sec == 120.0


def test_kernel_stage_timeout_1200_not_clamped_to_600(tmp_path: Path) -> None:
    from tests.unit_tests.kernel.runtime_scenarios import make_kernel

    kernel, _ = make_kernel(tmp_path / "implicit", stage_timeout=1200)
    try:
        assert kernel.coordinator._explicit_clock_budget is False
        budget = kernel.coordinator._resolve_request_clock_budget(ExecutionRequest(("r1200",), {"timeout": 1200}))
        assert budget.working_timeout_sec == 1200.0
        assert budget.wall_timeout_sec >= 1200.0
    finally:
        kernel.close()

    explicit_kernel, _ = make_kernel(
        tmp_path / "explicit",
        stage_timeout=1200,
        scheduling={"clock_budget": {"working_timeout_sec": 300.0, "wall_timeout_sec": 900.0}},
    )
    try:
        assert explicit_kernel.coordinator._explicit_clock_budget is True
        capped = explicit_kernel.coordinator._resolve_request_clock_budget(
            ExecutionRequest(("r1200-exp",), {"timeout": 1200})
        )
        assert capped.working_timeout_sec == 300.0
        assert capped.wall_timeout_sec == 900.0
    finally:
        explicit_kernel.close()


def test_coordinator_queued_wall_deadline_transitions_to_timed_out() -> None:
    clock = FakeClock(10.0)
    driver = ScriptedDriver()
    coord = Coordinator(
        None,
        scheduling={"quotas": {"search": {"frontier": 2}, "compute": {"slots": 1}}},
        clock=clock,
    )
    h1 = coord.submit(
        "holder",
        lambda: (
            yield ExecutionRequest(
                ("e-hold",),
                {"clock_budget": ClockBudget(wall_timeout_sec=100.0)},
                driver=driver,
            )
        ),
    )
    h2 = coord.submit(
        "queued",
        lambda: (yield ExecutionRequest(("e-q",), {"clock_budget": ClockBudget(wall_timeout_sec=5.0)}, driver=driver)),
    )
    coord.tick()
    coord.tick()
    assert not h1.done() and not h2.done()
    assert coord.lifecycles["e-q"].stage == ExecutionStage.QUEUED

    clock.advance(6.0)
    coord.tick()
    assert h2.done()
    assert coord.lifecycles["e-q"].stage == ExecutionStage.TIMED_OUT
    assert h2.result()["timed_out"] is True
    assert h2.result()["timeout_cause"] == "wall_deadline"

    driver.alive_map["e-hold"] = False
    while not h1.done():
        coord.tick()


def test_coordinator_verify_clean_false_quarantines_on_complete_timeout_and_cancel() -> None:
    # 1. Normal completion with verify_clean() == False -> QUARANTINED
    clock = FakeClock(0.0)
    d_complete = ScriptedDriver()
    d_complete.clean = False
    coord = Coordinator(None, clock=clock)
    h_comp = coord.submit("comp", lambda: (yield ExecutionRequest(("e-comp",), {}, driver=d_complete)))
    coord.tick()
    coord.tick()
    d_complete.alive_map["e-comp"] = False
    while not h_comp.done():
        coord.tick()
    assert coord.lifecycles["e-comp"].stage == ExecutionStage.QUARANTINED
    with pytest.raises(RuntimeError, match="verify_clean"):
        h_comp.result()

    # 2. Timeout with verify_clean() == False -> QUARANTINED
    d_to = ScriptedDriver()
    d_to.clean = False
    budget_to = ClockBudget(wall_timeout_sec=30.0, working_timeout_sec=2.0)
    h_to = coord.submit("to", lambda: (yield ExecutionRequest(("e-to",), {"clock_budget": budget_to}, driver=d_to)))
    coord.tick()
    coord.tick()
    clock.advance(3.0)
    coord.tick()
    assert h_to.done()
    assert coord.lifecycles["e-to"].stage == ExecutionStage.QUARANTINED

    # 3. Cancel / close with verify_clean() == False -> QUARANTINED
    d_cancel = ScriptedDriver()
    d_cancel.clean = False
    coord2 = Coordinator(None, clock=clock)
    h_cancel = coord2.submit("cancel", lambda: (yield ExecutionRequest(("e-can",), {}, driver=d_cancel)))
    coord2.tick()
    coord2.tick()
    assert coord2.lifecycles["e-can"].stage == ExecutionStage.RUNNING
    coord2.close()
    assert h_cancel.done()
    assert coord2.lifecycles["e-can"].stage == ExecutionStage.QUARANTINED


def test_coordinator_acquiring_launch_failure_rolls_back_quotas_and_commits_ledger(tmp_path: Path) -> None:
    ledger = SqliteLedger(tmp_path / "launch-fail.sqlite3")
    cfg = resolve_scheduling_config(
        {"quotas": {"search": {"frontier": 2}, "model": {"worker_limit": 2}, "compute": {"slots": 1}}}
    )
    scope = build_run_quota_scope("run-lf", cfg)
    coord = Coordinator(None, quota_scope=scope, ledger=ledger)

    d_fail = ScriptedDriver()
    d_fail.raise_on_launch = RuntimeError("launch exploded")
    ep = ("openai", "https://ep/v1", "worker")
    h1 = coord.submit("lf", lambda: (yield ExecutionRequest(("e-lf",), {"model_endpoint": ep}, driver=d_fail)))
    while not h1.done():
        coord.tick()

    with pytest.raises(RuntimeError, match="launch exploded"):
        h1.result()
    assert coord.lifecycles["e-lf"].stage == ExecutionStage.FAILED
    assert scope.compute.active_count == 0
    assert scope.model.snapshot()["openai:https://ep/v1:worker"]["active"] == 0
    row = ledger.get_execution("e-lf")
    assert row is not None and row["state"] == "Failed"
    assert ledger.list_unfinished_executions("run-lf") == []
    ledger.close()


def test_coordinator_close_honors_bounded_drain_timeout_without_hanging() -> None:
    clock = FakeClock(0.0)
    coord = Coordinator(
        None,
        clock_budget=ClockBudget(wall_timeout_sec=30.0, teardown_timeout_sec=0.5),
        clock=clock,
    )
    closed_calls: list[str] = []

    def slow_step(name: str):
        try:
            yield ExecutionRequest((name,), {}, driver=ScriptedDriver())
        finally:
            closed_calls.append(name)
            clock.advance(0.6)

    h1 = coord.submit("c1", lambda: slow_step("e1"))
    h2 = coord.submit("c2", lambda: slow_step("e2"))
    coord.tick()
    coord.tick()
    coord.close()

    # bounded_drain stopped after c1 exceeded 0.5s, and c2 was force-cancelled without invoking slow close.
    assert closed_calls == ["e1"]
    assert h1.done() and h2.done()
    with pytest.raises(CancelledError):
        h2.result()
    assert coord.calls == {}
    assert coord.executions == []


def test_coordinator_nested_model_endpoint_and_managed_target_endpoint(tmp_path: Path) -> None:
    clock = FakeClock(100.0)
    coord = Coordinator(
        None,
        scheduling={
            "quotas": {
                "search": {"frontier": 4},
                "model": {"worker_limit": 2, "target_limit": 2, "base_backoff_sec": 3.0},
                "compute": {"slots": 4},
            }
        },
        clock=clock,
    )

    class _Facts429Driver(ScriptedDriver):
        def poll(self, handle):
            return {
                "status": "failed",
                "alive": False,
                "reason": "rate limit",
                "facts": {"http_status": 429, "rate_limited": True, "retry_after": 6.0},
            }

    nested_model = {
        "model": {
            "provider": "openai",
            "role": "worker",
            "client": {"config": {"api_base": "https://shared.ep/v1"}},
        },
        "meter": {},
        "facts": [],
        "context": {},
    }
    h_w = coord.submit(
        "nested-w",
        lambda: (yield ExecutionRequest(("e-nw",), {"model": nested_model}, driver=_Facts429Driver())),
    )
    while not h_w.done():
        coord.tick()

    snap = coord.quota_scope.model.snapshot(now=clock())["openai:https://shared.ep/v1:worker"]
    assert snap["rate_limit_hits"] == 1
    assert snap["in_backoff"] is True
    assert snap["backoff_remaining_sec"] == pytest.approx(6.0)

    # ManagedEvaluation.iterate extracts target model endpoint for execute stage.
    class _Bench:
        grading_timeout = 5
        grader_id = "g"
        runtime_id = "r"
        metrics = {"score": {"unit": "fraction", "direction": "maximize", "aggregation": "mean", "failure_score": 0.0}}

        @classmethod
        def create(cls, prepared, context):
            return cls()

        def grade(self, task, output, *, timeout):
            return {"scores": {"score": 1.0}, "artifacts": []}

    class _Target:
        execution_timeout = 5
        usage_provider = "openai"

        def __init__(self, **cfg):
            self.config = cfg

        def execute(self, snapshot_id, task, *, timeout):
            return {"output": {}, "elapsed": 0.1, "status": "completed", "artifacts": []}

    tasks = (Task("t1", "c1", "val", {}),)
    prepared = evaluation_prepared(_Bench, tasks)
    target_spec = {
        "module": __name__,
        "name": "_Fake",
        "config": {"provider": "openai", "api_base": "https://shared.ep/v1"},
    }
    bench_spec = {
        "module": __name__,
        "name": "_Bench",
        "prepared": prepared,
        "runtime": {"directory": str(tmp_path), "run_id": "r", "root_id": "root"},
    }
    managed = ManagedEvaluation.__new__(ManagedEvaluation)
    managed.executor = None
    managed.target_spec = target_spec
    managed.benchmark_spec = bench_spec
    managed.target = _Target(provider="openai", api_base="https://shared.ep/v1")
    managed.benchmark = _Bench()
    managed.cancelled = lambda: False

    gen = managed.iterate("execute", tasks[0], None, "snap-1", 10.0, "exec-target-1")
    req = next(gen)
    assert req.kwargs["model_endpoint"] == ("openai", "https://shared.ep/v1", "target")
    gen.close()


def test_coordinator_unacquired_and_double_model_release_safety() -> None:
    clock = FakeClock(10.0)
    coord = Coordinator(
        None,
        scheduling={
            "quotas": {
                "search": {"frontier": 2},
                "model": {"worker_limit": 2, "base_backoff_sec": 5.0},
                "compute": {"slots": 1},
            }
        },
        clock=clock,
    )
    ep = ("openai", "https://ep/v1", "worker")

    class _RateLimitDriver(ScriptedDriver):
        def poll(self, handle):
            return {"status": "failed", "alive": False, "http_status": 429, "rate_limited": True}

    h1 = coord.submit(
        "rl",
        lambda: (yield ExecutionRequest(("e-rl",), {"model_endpoint": ep}, driver=_RateLimitDriver())),
    )
    while not h1.done():
        coord.tick()
    snap_before = coord.quota_scope.model.snapshot(now=clock())["openai:https://ep/v1:worker"]
    assert snap_before["active"] == 0
    assert snap_before["in_backoff"] is True

    # Submit second execution that gets cancelled while QUEUED (model_acquired is False).
    h2 = coord.submit(
        "queued-cancel",
        lambda: (yield ExecutionRequest(("e-qc",), {"model_endpoint": ep}, driver=ScriptedDriver())),
    )
    coord.tick()
    coord.cancel_all("abort")
    coord.tick()
    assert h2.done()

    # Backoff must NOT be cleared and active must remain 0.
    snap_after = coord.quota_scope.model.snapshot(now=clock())["openai:https://ep/v1:worker"]
    assert snap_after["active"] == 0
    assert snap_after["in_backoff"] is True


def test_kernel_and_evaluator_retry_policy_blocks_compilation_error_and_records_dlq(tmp_path: Path) -> None:
    from tests.unit_tests.kernel.runtime_scenarios import make_kernel

    # 1. Kernel._stage_steps blocks CompilationError even when retryable=True and records DLQ.
    kernel, root = make_kernel(tmp_path / "k-retry", max_retries=2)
    dispatched: list[str] = []

    def fake_iterate(execution_id, operator, method, args, **kwargs):
        dispatched.append(execution_id)
        yield None
        return {
            "execution_id": execution_id,
            "status": "failed",
            "failure_kind": "CompilationError",
            "reason": "CompilationError: syntax error",
            "retryable": True,
        }

    kernel.executor.iterate = fake_iterate
    try:
        with pytest.raises(ExecutionFailed):
            kernel.coordinator.run_calls(
                [lambda: kernel._stage_steps("attempt-0", "diagnose", (root, None, {"config": {}}), lambda v: v)]
            )
        assert len(dispatched) == 1
        dlq = kernel.scheduling_ledger.list_dead_letters(kernel.archive.run_id)
        assert len(dlq) == 1
        assert dlq[0]["failure_kind"] == "CompilationError"
        assert dlq[0]["retryable"] is False
    finally:
        kernel.close()

    # 2. Evaluator with RetryPolicy marks excluded CompilationError as failure_kind == "permanent".
    calls = []

    class _CompileFailTarget:
        execution_timeout = 5

        def execute(self, snapshot_id, task, *, timeout):
            calls.append(task.task_id)
            raise AdapterError("bad code", retryable=True, facts={"failure_kind": "CompilationError"})

    class _Bench:
        grading_timeout = 5
        grader_id = "g"
        runtime_id = "r"
        metrics = {"score": {"unit": "fraction", "direction": "maximize", "aggregation": "mean", "failure_score": 0.0}}

        @classmethod
        def create(cls, prepared, context):
            return cls()

        def grade(self, task, output, *, timeout):
            return {"scores": {"score": 1.0}, "artifacts": []}

    tasks = (Task("t1", "c1", "val", {}),)
    prepared = evaluation_prepared(_Bench, tasks)
    ev = Evaluator(
        tasks,
        _CompileFailTarget(),
        _Bench(),
        lambda fact: None,
        prepared=prepared,
        retry_policy=RetryPolicy(max_retries=2),
    )
    report = ev.evaluate(
        run_id="r-eval",
        evaluation_id="ev-1",
        snapshot_id="s-1",
        split="val",
        recovery=Recovery(max_retries=2),
    )
    assert len(calls) == 1
    assert report["items"][0]["status"] == "error"
    assert report["items"][0]["failure_kind"] == "permanent"


def test_evaluator_cancel_token_aborts_retry_sleep_immediately() -> None:
    calls: list[int] = []
    token = CancelToken()

    class _TransientTarget:
        execution_timeout = 5

        def execute(self, snapshot_id, task, *, timeout):
            calls.append(1)
            raise AdapterError("rate limited", retryable=True, wait=5.0, facts={"http_status": 429})

    class _Bench:
        grading_timeout = 5
        grader_id = "g"
        runtime_id = "r"
        metrics = {"score": {"unit": "fraction", "direction": "maximize", "aggregation": "mean", "failure_score": 0.0}}

        @classmethod
        def create(cls, prepared, context):
            return cls()

        def grade(self, task, output, *, timeout):
            return {"scores": {"score": 1.0}, "artifacts": []}

    tasks = (Task("t1", "c1", "val", {}),)
    prepared = evaluation_prepared(_Bench, tasks)
    ev = Evaluator(
        tasks,
        _TransientTarget(),
        _Bench(),
        lambda fact: None,
        prepared=prepared,
        retry_policy=RetryPolicy(max_retries=2),
        cancel_token=token,
    )

    def _cancel_soon() -> None:
        time.sleep(0.05)
        token.cancel("user_abort")

    t = threading.Thread(target=_cancel_soon, daemon=True)
    t.start()
    started = time.monotonic()
    report = ev.evaluate(
        run_id="r-can",
        evaluation_id="ev-can",
        snapshot_id="s-1",
        split="val",
        recovery=Recovery(max_retries=2, initial_delay=5.0, max_delay=5.0),
    )
    elapsed = time.monotonic() - started
    t.join(timeout=1.0)
    assert elapsed < 1.0
    assert len(calls) == 1
    assert report["items"][0]["status"] == "cancelled"


def test_kernel_startup_reconciles_stale_unfinished_ledger_executions(tmp_path: Path) -> None:
    from tests.unit_tests.kernel.runtime_scenarios import make_kernel

    kernel, _ = make_kernel(tmp_path / "reconcile")
    try:
        ledger = kernel.scheduling_ledger
        run_id = kernel.archive.run_id
        ledger.enqueue_execution("stale-exec-1", run_id, now=1.0)
        ledger.claim_execution("stale-exec-1", "dead-owner", ttl_sec=5.0, now=1.0)
        ledger.enqueue_execution("queued-exec-2", run_id, now=1.0)

        kernel._reconcile_scheduling_ledger()

        assert ledger.list_unfinished_executions(run_id) == []
        assert ledger.get_execution("stale-exec-1")["state"] == "Cancelled"
        assert ledger.get_execution("queued-exec-2")["state"] == "Cancelled"
    finally:
        kernel.close()


def test_shutdown_closes_nested_calls_once_and_remains_idempotent() -> None:
    coord = Coordinator(None)
    driver = ScriptedDriver()

    def child():
        yield ExecutionRequest(("pending-child",), {}, driver=driver)

    def parent():
        yield CallBatch([child], 1)

    def ready():
        if False:
            yield
        return "ready"

    pending = coord.submit("parent", parent)
    done = coord.submit("ready", ready)
    assert coord.wait_any((done,)).result() == "ready"
    assert not pending.done()
    # Shutdown snapshots include both the parent and its nested child. Closing
    # the parent first must not release the child twice in the later callback.
    coord.close()
    assert pending.done()
    with pytest.raises(CancelledError):
        pending.result()
    coord.require_idle()
    coord.close()


def test_coordinator_drain_keeps_cancel_token_open_for_follow_up_calls() -> None:
    coord = Coordinator(None)
    driver = ScriptedDriver()

    def pending_call():
        yield ExecutionRequest(("pending-work",), {}, driver=driver)

    def ready():
        if False:
            yield
        return "ready"

    pending = coord.submit("pending", pending_call)
    coord.tick()
    assert not pending.done()

    coord.drain()
    assert pending.done()
    with pytest.raises(CancelledError):
        pending.result()
    assert coord.calls == {}
    assert coord.executions == []
    assert not coord.cancel_token.is_cancelled
    assert not coord.cancellation_requested()

    assert coord.run_calls([ready]) == ("ready",)

    coord.close()
    assert coord.cancel_token.is_cancelled is True
    assert coord.cancel_token.reason == "coordinator_closed"


def test_coordinator_non_driver_executor_strips_scheduler_metadata_kwargs(tmp_path: Path) -> None:
    """ManagedEvaluation attaches `model_endpoint` (and callers may attach `resource_request`)
    to `ExecutionRequest.kwargs`; non-driver `executor.iterate` must receive only supervisor kwargs."""
    from types import SimpleNamespace

    captured_calls: list[tuple[tuple, dict]] = []

    class StrictSupervisorExecutor:
        def iterate(
            self,
            execution_id,
            spec,
            method,
            args,
            *,
            timeout,
            deadline=None,
            kwargs=None,
            cancelled=None,
            environment=None,
        ):
            captured_calls.append(
                (
                    (execution_id, spec, method, tuple(args)),
                    {
                        "timeout": timeout,
                        "deadline": deadline,
                        "kwargs": kwargs,
                        "has_cancelled": callable(cancelled),
                        "environment": environment,
                    },
                )
            )
            if False:
                yield
            return {"status": "completed", "output": "ok"}

    single_card_free = """
| 0 | Ascend950DT | OK | 500 60 0 / 0 |
|   |             | NA | 0 0 / 0 100 / 86016 |
"""
    probe = AscendNpuProbe(runner=lambda: single_card_free, uid_lookup=lambda pid: 99999)
    ledger = SqliteLedger(tmp_path / "nondriver-lease.sqlite3")
    manager = SqliteResourceLeaseManager(ledger, probes={"ascend_npu": probe})
    cfg = resolve_scheduling_config(
        {
            "quotas": {
                "search": {"frontier": 2},
                "model": {"target_limit": 1, "aimd_enabled": True},
                "compute": {"slots": 2},
                "exclusive": {"devices": ["0"]},
            }
        }
    )
    scope = build_run_quota_scope("run-nondriver", cfg, lease_manager=manager, probes={"ascend_npu": probe})
    fake_kernel = SimpleNamespace(executor=StrictSupervisorExecutor(), stop_reason=lambda: None)
    coord = Coordinator(fake_kernel, quota_scope=scope, ledger=ledger)

    req = ExecutionRequest(
        ("exec-nondriver-1", {"module": "m", "name": "T"}, "execute", ["snap-1", "task-1"]),
        {
            "timeout": 30.0,
            "deadline": 130.0,
            "kwargs": {"timeout": 30.0},
            "model_endpoint": ("openai", "https://ep.example/v1", "target"),
            "resource_request": ResourceRequest(domain="ascend_npu", count=1),
        },
    )
    handle = coord.submit("nondriver", lambda: (yield req))
    while not handle.done():
        coord.tick()
    assert handle.result() == {"status": "completed", "output": "ok"}
    assert len(captured_calls) == 1
    call_args, call_kw = captured_calls[0]
    assert call_args[0] == "exec-nondriver-1"
    assert call_kw["timeout"] == 30.0
    assert call_kw["environment"] == {"CORSI_ASSIGNED_DEVICES": "0"}
    assert coord.lifecycles["exec-nondriver-1"].stage == ExecutionStage.COMPLETED
    coord.close()


def test_coordinator_strips_scheduler_only_kwargs_before_executor_iterate() -> None:
    seen: list[tuple[tuple, dict]] = []

    class _StrictExecutor:
        def iterate(self, execution_id, *, timeout, cancelled=lambda: False):
            seen.append(((execution_id,), {"timeout": timeout, "cancelled": callable(cancelled)}))
            if False:
                yield None
            return {"status": "completed", "value": "ok"}

    class _FakeKernel:
        executor = _StrictExecutor()

        def stop_reason(self):
            return None

    coord = Coordinator(_FakeKernel())
    handle = coord.submit(
        "strip-kwargs",
        lambda: (
            yield ExecutionRequest(
                ("exec-strip-1",),
                {
                    "timeout": 5.0,
                    "model_endpoint": ("openai", "https://openrouter.ai/api/v1", "target"),
                    "clock_budget": {"wall_timeout_sec": 5.0},
                    "resource_request": {"compute_slots": 1},
                    "artifacts_dir": "/tmp/artifacts",
                },
            )
        ),
    )
    while not handle.done():
        coord.tick()

    assert handle.result() == {"status": "completed", "value": "ok"}
    assert seen == [(("exec-strip-1",), {"timeout": 5.0, "cancelled": True})]
    coord.close()
