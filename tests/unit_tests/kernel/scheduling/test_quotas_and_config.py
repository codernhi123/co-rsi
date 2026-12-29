# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""P0-3 tests for 4-D orthogonal quotas, run isolation, AIMD, cgroup detection, and 3-tier config."""

from __future__ import annotations

from pathlib import Path

import pytest

from corsi.kernel.scheduling import (
    InfeasibleRequestError,
    ModelEndpointPool,
    RunQuotaScope,
    build_run_quota_scope,
    detect_cgroup_resources,
    resolve_scheduling_config,
)
from corsi.substrate.leasing import ResourceRequest


class FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, delta: float) -> float:
        self.now += delta
        return self.now


def test_worker_rate_limit_aimd_does_not_block_independent_target_pool() -> None:
    clock = FakeClock(10.0)
    pool = ModelEndpointPool(
        default_worker_limit=4,
        default_target_limit=4,
        aimd_enabled=True,
        base_backoff_sec=2.0,
        max_backoff_sec=16.0,
        clock=clock,
    )
    # Two runs have strictly isolated pools.
    scope_a = build_run_quota_scope("run-a", resolve_scheduling_config({}))
    scope_b = build_run_quota_scope("run-b", resolve_scheduling_config({}))
    assert scope_a.model is not scope_b.model
    assert scope_a.search is not scope_b.search

    ok, reason, _ = pool.try_acquire("openai", "https://api.example/v1", "worker")
    assert ok and reason is None
    # Simulate 429 rate limit on worker -> halves limit (4 -> 2) and sets backoff 2s.
    pool.release("openai", "https://api.example/v1", "worker", success=False, rate_limited=True)
    ok_w, reason_w, wait_w = pool.try_acquire("openai", "https://api.example/v1", "worker")
    assert not ok_w
    assert reason_w == "model_rate_limit"
    assert wait_w == pytest.approx(2.0)

    # Target endpoint on SAME provider & URL must remain completely unblocked!
    for _ in range(4):
        ok_t, reason_t, _ = pool.try_acquire("openai", "https://api.example/v1", "target")
        assert ok_t and reason_t is None

    # After backoff expires + 3 consecutive successes, AIMD additively recovers 2 -> 3.
    clock.advance(2.1)
    for _ in range(3):
        ok_w, _, _ = pool.try_acquire("openai", "https://api.example/v1", "worker")
        assert ok_w
        pool.release("openai", "https://api.example/v1", "worker", success=True)
    snap = pool.snapshot()["openai:https://api.example/v1:worker"]
    assert snap["current_limit"] == 3


def test_cgroup_v2_and_v1_detection(tmp_path: Path) -> None:
    v2_root = tmp_path / "cgv2"
    v2_root.mkdir()
    (v2_root / "cpu.max").write_text("200000 100000\n", encoding="utf-8")
    (v2_root / "memory.max").write_text(str(2048 * 1024 * 1024), encoding="utf-8")
    cpus, mem_mb = detect_cgroup_resources(v2_root)
    assert 1 <= cpus <= 2
    assert 256 <= mem_mb <= 2048

    v1_root = tmp_path / "cgv1"
    (v1_root / "cpu").mkdir(parents=True)
    (v1_root / "memory").mkdir(parents=True)
    (v1_root / "cpu" / "cpu.cfs_quota_us").write_text("100000\n", encoding="utf-8")
    (v1_root / "cpu" / "cpu.cfs_period_us").write_text("100000\n", encoding="utf-8")
    (v1_root / "memory" / "memory.limit_in_bytes").write_text(str(1024 * 1024 * 1024), encoding="utf-8")
    cpus_v1, mem_v1 = detect_cgroup_resources(v1_root)
    assert cpus_v1 == 1
    assert 256 <= mem_v1 <= 1024


def test_three_tier_config_mapping_bottleneck_attribution_and_infeasible_fail_fast() -> None:
    # Tier 1: zero config
    tier1 = resolve_scheduling_config({}, cgroup_cpus=8, cgroup_memory_mb=16384)
    assert tier1.tier == "zero_config"
    assert tier1.compute_slots == 4
    assert tier1.model_aimd_enabled is True

    # Tier 2: single knob parallelism + profile + devices
    tier2 = resolve_scheduling_config(
        {"parallelism": 6, "profile": "conservative", "devices": ["0", "1"]},
        cgroup_cpus=8,
        cgroup_memory_mb=16384,
    )
    assert tier2.tier == "intent"
    assert tier2.compute_slots == 2
    assert tier2.exclusive_devices == ("0", "1")

    # Tier 3: expert overrides
    tier3 = resolve_scheduling_config(
        {
            "quotas": {
                "search": {"frontier": 6},
                "model": {"worker_limit": 3, "target_limit": 10},
                "compute": {"slots": 4, "cpu_cores": 2, "memory_mb": 4096},
                "exclusive": {"devices": ["2", "3"]},
            },
            "max_staleness": 3,
        },
        cgroup_cpus=8,
        cgroup_memory_mb=16384,
    )
    assert tier3.tier == "expert"
    assert tier3.search_frontier == 6
    assert tier3.model_worker_limit == 3
    assert tier3.model_target_limit == 10
    assert tier3.compute_slots == 4
    assert tier3.max_staleness == 3

    # Bottleneck attribution summary
    clock = FakeClock(50.0)
    scope: RunQuotaScope = build_run_quota_scope("run-diag", tier3)
    scope.model = ModelEndpointPool(default_worker_limit=2, default_target_limit=4, clock=clock)
    ok, _, _ = scope.model.try_acquire("p", "u", "worker")
    assert ok
    scope.model.release("p", "u", "worker", success=False, rate_limited=True)
    diag = scope.diagnose_bottleneck(now=clock())
    assert diag["primary_bottleneck"] == "model.worker"
    assert diag["wait_reason"] == "model_rate_limit"
    assert "429 backoff" in diag["summary"]

    # Infeasible exclusive request fails immediately
    assert scope.exclusive is not None
    with pytest.raises(InfeasibleRequestError):
        scope.exclusive.check_feasible(ResourceRequest(domain="ascend_npu", count=4))

    # Nested quotas and clock_budget reject unknown keys.
    with pytest.raises(ValueError, match=r"Unknown quotas\.model field\(s\)"):
        resolve_scheduling_config({"quotas": {"model": {"unknown_key": 1}}})
    with pytest.raises(ValueError, match=r"Unknown quotas\.compute field\(s\)"):
        resolve_scheduling_config({"quotas": {"compute": {"bogus": 2}}})
    with pytest.raises(ValueError, match=r"Unknown clock_budget field\(s\)"):
        resolve_scheduling_config({"clock_budget": {"bad_timeout": 10}})

    # Tier-2 + quotas overlay preserves Tier-2 baseline instead of jumping to Tier-3 ceiling.
    overlay = resolve_scheduling_config(
        {"parallelism": 2, "quotas": {"compute": {"slots": 3}}},
        cgroup_cpus=8,
        cgroup_memory_mb=16384,
    )
    assert overlay.tier == "expert"
    assert overlay.compute_slots == 3
    assert overlay.search_frontier == 2
    assert overlay.model_worker_limit == 2
    assert overlay.model_target_limit == 4


@pytest.mark.parametrize(
    "legacy_cfg",
    [
        {"max_operator_calls": 2},
        {"max_active_workers": 2},
        {"calls": 2, "executions": 2},
    ],
)
def test_resolve_scheduling_config_rejects_legacy_keys(legacy_cfg):
    with pytest.raises(ValueError, match=r"Unknown scheduling field\(s\)"):
        resolve_scheduling_config(legacy_cfg)

    # quotas.model.base_backoff_sec and max_backoff_sec wire into ModelEndpointPool.
    backoff_cfg = resolve_scheduling_config(
        {"quotas": {"model": {"base_backoff_sec": 5.0, "max_backoff_sec": 45.0}}}
    )
    backoff_scope = build_run_quota_scope("run-backoff", backoff_cfg)
    assert backoff_scope.model.base_backoff_sec == pytest.approx(5.0)
    assert backoff_scope.model.max_backoff_sec == pytest.approx(45.0)

    # configuration.scheduling_options validates string keys and wraps into ConfigurationError.
    from corsi.substrate.configuration import ConfigurationError, scheduling_options

    with pytest.raises(ConfigurationError):
        scheduling_options({1: "bad"})
    with pytest.raises(ConfigurationError):
        scheduling_options({"quotas": {"model": {"unknown": 1}}})
