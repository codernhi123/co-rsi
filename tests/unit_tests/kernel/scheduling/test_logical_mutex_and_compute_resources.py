# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for LogicalMutexPool and Coordinator logical mutex scheduling integration."""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from corsi.adapters.shared.resource_probes import AscendNpuProbe
from corsi.kernel.scheduling import (
    Coordinator,
    ExecutionRequest,
    ExecutionStage,
    InfeasibleRequestError,
    build_run_quota_scope,
    resolve_scheduling_config,
)
from corsi.kernel.scheduling.quotas import LogicalMutexPool
from corsi.substrate.execution import ExecutionDriver, ExecutionHandle
from corsi.substrate.leasing import ProbeError, ResourceRequest, SqliteLedger, SqliteResourceLeaseManager

pytestmark = pytest.mark.unit


class _ScriptedDriver(ExecutionDriver):
    driver_type = "scripted"

    def __init__(self) -> None:
        self.launched: list[dict] = []
        self.alive_map: dict[str, bool] = {}
        self.raise_for: dict[str, BaseException] = {}

    def launch(self, spec):
        eid = str(spec["execution_id"])
        exc = self.raise_for.get(eid)
        if exc is not None:
            raise exc
        self.launched.append(dict(spec))
        self.alive_map.setdefault(eid, True)
        return ExecutionHandle(execution_id=eid, driver_type=self.driver_type, lease_generation=1, remote_ref=eid)

    def poll(self, handle):
        alive = self.alive_map.get(handle.execution_id, False)
        return {"status": "running" if alive else "completed", "alive": alive, "returncode": 0 if not alive else None}

    def is_alive(self, handle) -> bool:
        return self.alive_map.get(handle.execution_id, False)

    @staticmethod
    def fetch_artifacts(handle, dest_dir: str):
        return {"artifacts": []}

    def drain(self, handle, grace_sec: float) -> bool:
        self.alive_map[handle.execution_id] = False
        return True

    def force_kill(self, handle) -> None:
        self.alive_map[handle.execution_id] = False

    @staticmethod
    def verify_clean(handle) -> bool:
        return True


def _make_scope(run_id: str = "run-logical", *, slots: int = 4, frontier: int = 4):
    cfg = resolve_scheduling_config(
        {"quotas": {"search": {"frontier": frontier}, "compute": {"slots": slots}}}
    )
    return build_run_quota_scope(run_id, cfg)


@pytest.mark.parametrize(
    "bad_req",
    [
        ResourceRequest(domain="eval_db", count=0),
        ResourceRequest(domain="eval_db", count=-2),
        ResourceRequest(domain="eval_db", count=True),  # type: ignore[arg-type]
        ResourceRequest(domain="eval_db", count=2, allowed_ids=("slot-a",)),
        ResourceRequest(domain="eval_db", count=2, allowed_ids=("slot-a", "slot-a")),
    ],
)
def test_logical_mutex_check_feasible_rejects_invalid_requests(bad_req: ResourceRequest) -> None:
    pool = LogicalMutexPool()
    with pytest.raises(InfeasibleRequestError):
        pool.check_feasible(bad_req)


def test_logical_mutex_check_feasible_validation() -> None:
    pool = LogicalMutexPool()
    pool.check_feasible(ResourceRequest(domain="eval_db", count=1))
    pool.check_feasible(ResourceRequest(domain="eval_db", count=1, allowed_ids=()))
    pool.check_feasible(ResourceRequest(domain="eval_db", count=2, allowed_ids=("slot-a", "slot-b")))


def test_logical_mutex_exclusion_idempotency_and_owner_release() -> None:
    pool = LogicalMutexPool()
    req = ResourceRequest(domain="eval_db", count=1)

    assert pool.try_acquire("owner-1", req) is True
    assert pool.try_acquire("owner-1", req) is True  # idempotent for same owner
    assert pool.try_acquire("owner-2", req) is False
    assert pool.active_holders("eval_db") == ("owner-1",)

    # Non-owner release must not steal or clear owner-1's lock.
    pool.release("owner-2", req)
    assert pool.active_holders("eval_db") == ("owner-1",)
    assert pool.try_acquire("owner-2", req) is False

    pool.release("owner-1", req)
    assert pool.active_holders("eval_db") == ()
    assert pool.try_acquire("owner-2", req) is True
    assert pool.active_holders() == ("owner-2",)


def test_logical_mutex_claim_pool_multi_domain_and_allowed_ids() -> None:
    pool = LogicalMutexPool()

    # Different domains run in parallel without blocking each other.
    db_req = ResourceRequest(domain="eval_db", count=1)
    fs_req = ResourceRequest(domain="eval_fs", count=1)
    assert pool.try_acquire("exec-a", db_req) is True
    assert pool.try_acquire("exec-b", fs_req) is True
    assert pool.active_holders("eval_db") == ("exec-a",)
    assert pool.active_holders("eval_fs") == ("exec-b",)
    assert set(pool.active_holders()) == {"exec-a", "exec-b"}

    # Different claim_pools under the same domain run in parallel.
    shard_1 = ResourceRequest(domain="cache", claim_pool="shard-1", count=1)
    shard_2 = ResourceRequest(domain="cache", claim_pool="shard-2", count=1)
    assert pool.try_acquire("exec-c", shard_1) is True
    assert pool.try_acquire("exec-d", shard_2) is True
    assert pool.try_acquire("exec-e", shard_1) is False
    pool.release("exec-c", shard_1)
    assert pool.try_acquire("exec-e", shard_1) is True

    # allowed_ids allocate distinct logical slots; overlapping sets conflict.
    slot_ab_2 = ResourceRequest(domain="sim", count=2, allowed_ids=("a", "b"))
    slot_a_1 = ResourceRequest(domain="sim", count=1, allowed_ids=("a",))
    slot_c_1 = ResourceRequest(domain="sim", count=1, allowed_ids=("c",))
    whole_sim = ResourceRequest(domain="sim", count=1)
    assert pool.try_acquire("exec-s1", slot_ab_2) is True
    assert pool.try_acquire("exec-s2", slot_a_1) is False
    assert pool.try_acquire("exec-s3", slot_c_1) is True
    assert pool.try_acquire("exec-s4", whole_sim) is False
    pool.release("exec-s1", slot_ab_2)
    assert pool.try_acquire("exec-s2", slot_a_1) is True
    pool.release("exec-s2", slot_a_1)
    pool.release("exec-s3", slot_c_1)
    assert pool.try_acquire("exec-s4", whole_sim) is True


def test_logical_mutex_thread_safety_prevents_overlap() -> None:
    pool = LogicalMutexPool()
    req = ResourceRequest(domain="race_domain", count=1)
    barrier = threading.Barrier(4)
    winners: list[str] = []
    lock = threading.Lock()

    def worker(owner_id: str) -> None:
        barrier.wait(timeout=5)
        if pool.try_acquire(owner_id, req):
            with lock:
                winners.append(owner_id)

    threads = [threading.Thread(target=worker, args=(f"t-{i}",)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()

    assert len(winners) == 1
    assert pool.active_holders("race_domain") == (winners[0],)


def test_run_quota_scope_isolates_logical_mutex_pools() -> None:
    scope_a = _make_scope("run-a")
    scope_b = _make_scope("run-b")
    assert scope_a.logical_mutex is not scope_b.logical_mutex
    req = ResourceRequest(domain="shared_name", count=1)
    assert scope_a.logical_mutex.try_acquire("exec-1", req) is True
    assert scope_b.logical_mutex.try_acquire("exec-2", req) is True


def test_coordinator_logical_mutex_serializes_and_allows_unrelated_concurrency() -> None:
    driver = _ScriptedDriver()
    coord = Coordinator(None, quota_scope=_make_scope(slots=4, frontier=4))

    req_lock_1 = ExecutionRequest(
        ("e-lock-1",), {"resource_request": ResourceRequest(domain="eval_db", count=1)}, driver=driver
    )
    req_lock_2 = ExecutionRequest(
        ("e-lock-2",), {"resource_request": ResourceRequest(domain="eval_db", count=1)}, driver=driver
    )
    req_free = ExecutionRequest(("e-free",), {}, driver=driver)
    req_other_domain = ExecutionRequest(
        ("e-other",), {"resource_request": ResourceRequest(domain="eval_fs", count=1)}, driver=driver
    )

    h1 = coord.submit("lock-1", lambda: (yield req_lock_1))
    h2 = coord.submit("lock-2", lambda: (yield req_lock_2))
    hf = coord.submit("free", lambda: (yield req_free))
    ho = coord.submit("other", lambda: (yield req_other_domain))

    coord.tick()
    coord.tick()

    launched_ids = [item["execution_id"] for item in driver.launched]
    assert "e-lock-1" in launched_ids
    assert "e-free" in launched_ids
    assert "e-other" in launched_ids
    assert "e-lock-2" not in launched_ids
    assert coord.lifecycles["e-lock-2"].wait_reason == "resource_lease_busy"
    for spec in driver.launched:
        assert "CORSI_ASSIGNED_DEVICES" not in (spec.get("env") or {})

    driver.alive_map["e-lock-1"] = False
    driver.alive_map["e-free"] = False
    driver.alive_map["e-other"] = False
    coord.tick()
    coord.tick()

    launched_ids = [item["execution_id"] for item in driver.launched]
    assert "e-lock-2" in launched_ids
    assert coord.quota_scope.logical_mutex.active_holders("eval_db") == ("e-lock-2",)
    for spec in driver.launched:
        assert "CORSI_ASSIGNED_DEVICES" not in (spec.get("env") or {})

    driver.alive_map["e-lock-2"] = False
    while not (h1.done() and h2.done() and hf.done() and ho.done()):
        coord.tick()

    assert coord.quota_scope.logical_mutex.active_holders() == ()
    assert coord.lifecycles["e-lock-1"].stage == ExecutionStage.COMPLETED
    assert coord.lifecycles["e-lock-2"].stage == ExecutionStage.COMPLETED


def test_coordinator_logical_mutex_infeasible_fails_fast() -> None:
    driver = _ScriptedDriver()
    coord = Coordinator(None, quota_scope=_make_scope())
    bad_req = ExecutionRequest(
        ("e-bad",),
        {"resource_request": ResourceRequest(domain="eval_db", count=2, allowed_ids=("only-one",))},
        driver=driver,
    )
    h_bad = coord.submit("bad", lambda: (yield bad_req))
    while not h_bad.done():
        coord.tick()

    with pytest.raises(InfeasibleRequestError):
        h_bad.result()
    assert driver.launched == []
    assert coord.lifecycles["e-bad"].stage == ExecutionStage.FAILED
    assert coord.quota_scope.logical_mutex.active_holders() == ()


def test_coordinator_logical_mutex_releases_on_launch_failure_and_cancellation() -> None:
    driver = _ScriptedDriver()
    driver.raise_for["e-fail"] = RuntimeError("launch boom")
    coord = Coordinator(None, quota_scope=_make_scope())

    # 1. Launch failure must release mutex so next execution proceeds.
    req_fail = ExecutionRequest(
        ("e-fail",), {"resource_request": ResourceRequest(domain="eval_db", count=1)}, driver=driver
    )
    h_fail = coord.submit("fail", lambda: (yield req_fail))
    while not h_fail.done():
        coord.tick()
    with pytest.raises(RuntimeError, match="launch boom"):
        h_fail.result()
    assert coord.quota_scope.logical_mutex.active_holders("eval_db") == ()

    # 2. Cancellation while running releases mutex cleanly without deadlock.
    coord.failure = None
    req_cancel = ExecutionRequest(
        ("e-cancel",), {"resource_request": ResourceRequest(domain="eval_db", count=1)}, driver=driver
    )
    h_cancel = coord.submit("cancel-me", lambda: (yield req_cancel))
    coord.tick()
    coord.tick()
    assert coord.quota_scope.logical_mutex.active_holders("eval_db") == ("e-cancel",)

    assert coord.cancel(h_cancel) is True
    while not h_cancel.done():
        coord.tick()
    assert coord.lifecycles["e-cancel"].stage == ExecutionStage.CANCELLED
    assert coord.quota_scope.logical_mutex.active_holders("eval_db") == ()

    # 3. Follow-up execution acquires the released lock and completes.
    req_next = ExecutionRequest(
        ("e-next",), {"resource_request": ResourceRequest(domain="eval_db", count=1)}, driver=driver
    )
    h_next = coord.submit("next", lambda: (yield req_next))
    coord.tick()
    coord.tick()
    assert coord.quota_scope.logical_mutex.active_holders("eval_db") == ("e-next",)
    driver.alive_map["e-next"] = False
    while not h_next.done():
        coord.tick()
    assert coord.lifecycles["e-next"].stage == ExecutionStage.COMPLETED
    assert coord.quota_scope.logical_mutex.active_holders("eval_db") == ()


def test_coordinator_logical_mutex_nondriver_omits_assigned_devices_and_metadata() -> None:
    captured: list[tuple[tuple, dict]] = []

    class FakeExecutor:
        @staticmethod
        def iterate(*args, **kwargs):
            captured.append((args, dict(kwargs)))
            yield None
            return {"status": "completed"}

    kernel = SimpleNamespace(executor=FakeExecutor(), stop_reason=lambda: None)
    coord = Coordinator(kernel, quota_scope=_make_scope(slots=2, frontier=2))

    req_1 = ExecutionRequest(
        ("nd-1",), {"resource_request": ResourceRequest(domain="eval_db", count=1), "timeout": 10.0}
    )
    req_2 = ExecutionRequest(
        ("nd-2",), {"resource_request": ResourceRequest(domain="eval_db", count=1), "timeout": 10.0}
    )
    h1 = coord.submit("nd-1", lambda: (yield req_1))
    h2 = coord.submit("nd-2", lambda: (yield req_2))

    coord.tick()
    coord.tick()
    assert len(captured) == 1
    assert captured[0][0] == ("nd-1",)
    assert "resource_request" not in captured[0][1]
    assert "environment" not in captured[0][1]
    assert coord.lifecycles["nd-2"].wait_reason == "resource_lease_busy"

    while not (h1.done() and h2.done()):
        coord.tick()
    assert len(captured) == 2
    assert "environment" not in captured[1][1]
    assert coord.quota_scope.logical_mutex.active_holders() == ()


def test_coordinator_routes_hardware_domain_to_lease_manager_and_other_to_logical_mutex(tmp_path: Path) -> None:
    single_card_free = """
| 0 | Ascend950DT | OK | 500 60 0 / 0 |
|   |             | NA | 0 0 / 0 100 / 86016 |
"""
    probe = AscendNpuProbe(runner=lambda: single_card_free, uid_lookup=lambda pid: 99999)
    ledger = SqliteLedger(tmp_path / "mixed-exclusive.sqlite3")
    try:
        manager = SqliteResourceLeaseManager(ledger, probes={"ascend_npu": probe})
        cfg = resolve_scheduling_config(
            {"quotas": {"search": {"frontier": 4}, "compute": {"slots": 4}, "exclusive": {"devices": ["0"]}}}
        )
        scope = build_run_quota_scope("run-mixed", cfg, lease_manager=manager, probes={"ascend_npu": probe})
        coord = Coordinator(None, quota_scope=scope, ledger=ledger)
        driver = _ScriptedDriver()

        req_hw = ExecutionRequest(
            ("e-hw",), {"resource_request": ResourceRequest(domain="ascend_npu", count=1)}, driver=driver
        )
        req_log = ExecutionRequest(
            ("e-log",),
            {"resource_request": ResourceRequest(domain="eval_workspace", count=1, logical=True)},
            driver=driver,
        )

        h_hw = coord.submit("hw", lambda: (yield req_hw))
        h_log = coord.submit("log", lambda: (yield req_log))
        coord.tick()
        coord.tick()

        by_id = {spec["execution_id"]: spec for spec in driver.launched}
        assert set(by_id) == {"e-hw", "e-log"}
        assert by_id["e-hw"]["env"]["CORSI_ASSIGNED_DEVICES"] == "0"
        assert "CORSI_ASSIGNED_DEVICES" not in (by_id["e-log"].get("env") or {})
        assert coord.quota_scope.logical_mutex.active_holders("eval_workspace") == ("e-log",)
        assert coord.quota_scope.logical_mutex.active_holders("ascend_npu") == ()

        driver.alive_map["e-hw"] = False
        driver.alive_map["e-log"] = False
        while not (h_hw.done() and h_log.done()):
            coord.tick()

        assert coord.lifecycles["e-hw"].stage == ExecutionStage.COMPLETED
        assert coord.lifecycles["e-log"].stage == ExecutionStage.COMPLETED
        assert coord.quota_scope.logical_mutex.active_holders() == ()
    finally:
        ledger.close()


def test_coordinator_unknown_hardware_domain_fails_closed_with_probe_error(tmp_path: Path) -> None:
    single_card_free = """
| 0 | Ascend950DT | OK | 500 60 0 / 0 |
|   |             | NA | 0 0 / 0 100 / 86016 |
"""
    probe = AscendNpuProbe(runner=lambda: single_card_free, uid_lookup=lambda pid: 99999)
    ledger = SqliteLedger(tmp_path / "unknown-hw-domain.sqlite3")
    try:
        manager = SqliteResourceLeaseManager(ledger, probes={"ascend_npu": probe})
        cfg = resolve_scheduling_config(
            {"quotas": {"search": {"frontier": 2}, "compute": {"slots": 2}, "exclusive": {"devices": ["0"]}}}
        )
        scope = build_run_quota_scope("run-hw-strict", cfg, lease_manager=manager, probes={"ascend_npu": probe})
        coord = Coordinator(None, quota_scope=scope, ledger=ledger)
        driver = _ScriptedDriver()

        req_unknown = ExecutionRequest(
            ("e-unknown",), {"resource_request": ResourceRequest(domain="npu", count=1)}, driver=driver
        )
        handle = coord.submit("unknown-hw", lambda: (yield req_unknown))
        while not handle.done():
            coord.tick()

        with pytest.raises(ProbeError, match="npu"):
            handle.result()
        assert driver.launched == []
        assert coord.lifecycles["e-unknown"].stage == ExecutionStage.FAILED
        assert coord.quota_scope.logical_mutex.active_holders() == ()
    finally:
        ledger.close()
