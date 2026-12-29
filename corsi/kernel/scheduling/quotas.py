# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Four-dimensional orthogonal quotas with run-scoped isolation, cgroup awareness, and AIMD."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from corsi.substrate.execution.lifecycle import WaitReason
from corsi.substrate.execution.retry_policy import InfeasibleRequestError

if TYPE_CHECKING:
    from corsi.substrate.execution.config_mapping import ResolvedSchedulingConfig
    from corsi.substrate.leasing.lease_manager import SqliteResourceLeaseManager
    from corsi.substrate.leasing.probe_spi import ResourceProbe, ResourceRequest

EndpointKey = tuple[str, str, str]  # (provider, endpoint, role)


class SearchFrontierQuota:
    """Dimension 1: bounds active search branches / frontier window within one run."""

    def __init__(self, max_frontier: int = 1) -> None:
        if isinstance(max_frontier, bool) or not isinstance(max_frontier, int) or max_frontier < 1:
            raise ValueError(f"max_frontier must be >= 1, got {max_frontier!r}")
        self.max_frontier = max_frontier
        self._active: dict[str, int] = {}
        self._lock = threading.Lock()

    def set_max_frontier(self, limit: int) -> None:
        with self._lock:
            self.max_frontier = limit

    @property
    def active_count(self) -> int:
        with self._lock:
            return len(self._active)

    @property
    def is_full(self) -> bool:
        with self._lock:
            return len(self._active) >= self.max_frontier

    def try_acquire(self, key: str, *, priority: int = 0) -> bool:
        with self._lock:
            if key in self._active:
                return True
            if len(self._active) >= self.max_frontier:
                return False
            self._active[key] = priority
            return True

    def release(self, key: str) -> None:
        with self._lock:
            self._active.pop(key, None)


@dataclass
class _EndpointBucket:
    max_concurrency: int
    current_limit: int
    min_concurrency: int = 1
    active: int = 0
    consecutive_successes: int = 0
    increase_after: int = 3
    backoff_until: float = 0.0
    backoff_sec: float = 0.0
    base_backoff_sec: float = 0.5
    max_backoff_sec: float = 30.0
    rate_limit_hits: int = 0


class ModelEndpointPool:
    """Dimension 2: per-(provider, endpoint, role) pool with AIMD rate-limit control.

    Worker endpoints and Target endpoints remain strictly isolated even when
    talking to the same provider/URL.
    """

    def __init__(
        self,
        *,
        default_worker_limit: int = 4,
        default_target_limit: int = 8,
        aimd_enabled: bool = True,
        base_backoff_sec: float = 0.5,
        max_backoff_sec: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.default_worker_limit = max(1, default_worker_limit)
        self.default_target_limit = max(1, default_target_limit)
        self.aimd_enabled = aimd_enabled
        self.base_backoff_sec = base_backoff_sec
        self.max_backoff_sec = max_backoff_sec
        self._clock = clock
        self._buckets: dict[EndpointKey, _EndpointBucket] = {}
        self._role_limits: dict[str, int] = {
            "worker": self.default_worker_limit,
            "target": self.default_target_limit,
        }
        self._lock = threading.Lock()

    def set_role_limit(self, role: str, limit: int) -> None:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError(f"Role limit must be >= 1, got {limit!r}")
        with self._lock:
            self._role_limits[role] = limit
            for (_, _, b_role), bucket in self._buckets.items():
                if b_role == role:
                    bucket.max_concurrency = limit
                    bucket.current_limit = min(bucket.current_limit, limit)

    def configure_backoff(
        self,
        *,
        aimd_enabled: bool,
        base_backoff_sec: float,
        max_backoff_sec: float,
    ) -> None:
        with self._lock:
            self.aimd_enabled = aimd_enabled
            self.base_backoff_sec = base_backoff_sec
            self.max_backoff_sec = max_backoff_sec
            for bucket in self._buckets.values():
                bucket.base_backoff_sec = base_backoff_sec
                bucket.max_backoff_sec = max_backoff_sec

    def _bucket_for(self, key: EndpointKey) -> _EndpointBucket:
        bucket = self._buckets.get(key)
        if bucket is None:
            limit = self._role_limits.get(key[2], self.default_worker_limit)
            bucket = _EndpointBucket(
                max_concurrency=limit,
                current_limit=limit,
                base_backoff_sec=self.base_backoff_sec,
                max_backoff_sec=self.max_backoff_sec,
            )
            self._buckets[key] = bucket
        return bucket

    def try_acquire(
        self,
        provider: str,
        endpoint: str,
        role: str,
        *,
        now: float | None = None,
    ) -> tuple[bool, WaitReason | None, float]:
        ts = float(self._clock()) if now is None else float(now)
        key = (provider, endpoint, role)
        with self._lock:
            bucket = self._bucket_for(key)
            if ts < bucket.backoff_until:
                return False, "model_rate_limit", max(0.0, bucket.backoff_until - ts)
            if bucket.active >= bucket.current_limit:
                return False, "model_rate_limit", 0.0
            bucket.active += 1
            return True, None, 0.0

    def release(
        self,
        provider: str,
        endpoint: str,
        role: str,
        *,
        success: bool = True,
        rate_limited: bool = False,
        retry_after_sec: float | None = None,
        now: float | None = None,
    ) -> None:
        ts = float(self._clock()) if now is None else float(now)
        key = (provider, endpoint, role)
        with self._lock:
            bucket = self._bucket_for(key)
            if bucket.active > 0:
                bucket.active -= 1
            if not self.aimd_enabled:
                return
            if rate_limited:
                bucket.rate_limit_hits += 1
                bucket.current_limit = max(bucket.min_concurrency, bucket.current_limit // 2)
                bucket.consecutive_successes = 0
                next_backoff = (
                    bucket.base_backoff_sec
                    if bucket.backoff_sec <= 0
                    else min(bucket.max_backoff_sec, bucket.backoff_sec * 2.0)
                )
                if retry_after_sec is not None and retry_after_sec > 0:
                    next_backoff = max(next_backoff, float(retry_after_sec))
                bucket.backoff_sec = min(bucket.max_backoff_sec, next_backoff)
                bucket.backoff_until = ts + bucket.backoff_sec
                return
            if success:
                bucket.backoff_sec = 0.0
                bucket.consecutive_successes += 1
                if bucket.consecutive_successes >= bucket.increase_after:
                    bucket.consecutive_successes = 0
                    bucket.current_limit = min(bucket.max_concurrency, bucket.current_limit + 1)

    def snapshot(self, *, now: float | None = None) -> dict[str, dict[str, object]]:
        ts = float(self._clock()) if now is None else float(now)
        with self._lock:
            return {
                f"{provider}:{endpoint}:{role}": {
                    "provider": provider,
                    "endpoint": endpoint,
                    "role": role,
                    "active": bucket.active,
                    "current_limit": bucket.current_limit,
                    "max_concurrency": bucket.max_concurrency,
                    "in_backoff": ts < bucket.backoff_until,
                    "backoff_remaining_sec": max(0.0, bucket.backoff_until - ts),
                    "rate_limit_hits": bucket.rate_limit_hits,
                }
                for (provider, endpoint, role), bucket in self._buckets.items()
            }


class ComputeSandboxPool:
    """Dimension 3: host/cgroup-aligned compute & sandbox concurrency slots."""

    def __init__(
        self,
        *,
        max_slots: int = 1,
        cpu_quota_cores: int = 1,
        memory_limit_mb: int = 2048,
    ) -> None:
        if isinstance(max_slots, bool) or not isinstance(max_slots, int) or max_slots < 1:
            raise ValueError(f"max_slots must be >= 1, got {max_slots!r}")
        self.max_slots = max_slots
        self.cpu_quota_cores = max(1, cpu_quota_cores)
        self.memory_limit_mb = max(256, memory_limit_mb)
        self._active: set[str] = set()
        self._suspended: set[str] = set()
        self._lock = threading.Lock()

    def configure_limits(
        self,
        *,
        max_slots: int,
        cpu_quota_cores: int,
        memory_limit_mb: int,
    ) -> None:
        with self._lock:
            self.max_slots = max_slots
            self.cpu_quota_cores = cpu_quota_cores
            self.memory_limit_mb = memory_limit_mb

    @property
    def active_count(self) -> int:
        with self._lock:
            return len(self._active)

    def try_acquire(self, execution_id: str) -> bool:
        with self._lock:
            if execution_id in self._active:
                return True
            if len(self._active) >= self.max_slots:
                return False
            self._suspended.discard(execution_id)
            self._active.add(execution_id)
            return True

    def suspend(self, execution_id: str) -> None:
        """Lend the compute slot while waiting on a child call (waiting_child)."""
        with self._lock:
            if execution_id in self._active:
                self._active.remove(execution_id)
                self._suspended.add(execution_id)

    def resume(self, execution_id: str) -> bool:
        """Re-acquire the compute slot when child wait completes."""
        with self._lock:
            if execution_id in self._active:
                return True
            if len(self._active) >= self.max_slots:
                return False
            self._suspended.discard(execution_id)
            self._active.add(execution_id)
            return True

    def release(self, execution_id: str) -> None:
        with self._lock:
            self._active.discard(execution_id)
            self._suspended.discard(execution_id)


class ExclusiveResourceQuota:
    """Dimension 4: optional pool for exclusive physical devices or stateful nodes."""

    def __init__(
        self,
        *,
        lease_manager: SqliteResourceLeaseManager | None = None,
        probes: dict[str, ResourceProbe] | None = None,
        allowed_ids: tuple[str, ...] | None = None,
    ) -> None:
        self.lease_manager = lease_manager
        self.probes = dict(probes or {})
        self.allowed_ids = allowed_ids

    def check_feasible(self, req: ResourceRequest) -> None:
        if req.count < 1:
            raise InfeasibleRequestError("Resource request count must be positive")
        probe = self.probes.get(req.domain)
        if probe is None:
            if self.allowed_ids is not None and req.count > len(self.allowed_ids):
                raise InfeasibleRequestError(
                    f"Requested {req.count} {req.domain} devices, only {len(self.allowed_ids)} allowed"
                )
            return
        ids = req.allowed_ids if req.allowed_ids is not None else self.allowed_ids
        snapshots = probe.inspect(ids)
        healthy_count = sum(1 for snap in snapshots if snap.healthy)
        if req.count > healthy_count:
            raise InfeasibleRequestError(
                f"Requested {req.count} {req.domain} devices, but only {healthy_count} healthy available"
            )


class LogicalMutexPool:
    """Thread-safe logical mutual-exclusion pool for non-hardware resource domains."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._whole_pool_holders: dict[tuple[str, str | None], str] = {}
        self._slot_holders: dict[tuple[str, str | None], dict[str, str]] = {}

    @staticmethod
    def _normalize_allowed_ids(req: ResourceRequest) -> tuple[str, ...]:
        if not req.allowed_ids:
            return ()
        if isinstance(req.allowed_ids, (str, bytes)):
            raise InfeasibleRequestError("Resource request allowed_ids must be a sequence of IDs, not a string")
        return tuple(dict.fromkeys(str(item) for item in req.allowed_ids))

    def check_feasible(self, req: ResourceRequest) -> None:
        """Validate logical mutex request feasibility and fail fast on invalid requests."""
        if isinstance(req.count, bool) or not isinstance(req.count, int) or req.count < 1:
            raise InfeasibleRequestError("Resource request count must be positive")
        allowed = self._normalize_allowed_ids(req)
        if allowed and len(allowed) < req.count:
            raise InfeasibleRequestError(
                f"Requested {req.count} {req.domain} logical slots, only {len(allowed)} unique allowed_ids"
            )

    def _try_acquire_whole_pool(self, owner_id: str, pool_key: tuple[str, str | None]) -> bool:
        holder = self._whole_pool_holders.get(pool_key)
        if holder is not None:
            return holder == owner_id
        slots = self._slot_holders.get(pool_key)
        if slots and any(slot_owner != owner_id for slot_owner in slots.values()):
            return False
        self._whole_pool_holders[pool_key] = owner_id
        return True

    def try_acquire(self, owner_id: str, req: ResourceRequest) -> bool:
        """Attempt non-blocking exclusive acquisition; idempotent for the current owner."""
        self.check_feasible(req)
        pool_key = (req.domain, req.claim_pool)
        allowed = self._normalize_allowed_ids(req)
        with self._lock:
            if not allowed:
                return self._try_acquire_whole_pool(owner_id, pool_key)
            whole_holder = self._whole_pool_holders.get(pool_key)
            if whole_holder is not None and whole_holder != owner_id:
                return False
            slots = self._slot_holders.setdefault(pool_key, {})
            owned = [sid for sid in allowed if slots.get(sid) == owner_id]
            if len(owned) >= req.count:
                return True
            free = [sid for sid in allowed if sid not in slots]
            needed = req.count - len(owned)
            if len(free) < needed:
                if not slots:
                    del self._slot_holders[pool_key]
                return False
            for sid in free[:needed]:
                slots[sid] = owner_id
            return True

    def release(self, owner_id: str, req: ResourceRequest) -> None:
        """Release any logical mutex or slots held by owner_id for req."""
        pool_key = (req.domain, req.claim_pool)
        allowed = self._normalize_allowed_ids(req)
        with self._lock:
            if not allowed:
                if self._whole_pool_holders.get(pool_key) == owner_id:
                    del self._whole_pool_holders[pool_key]
                return
            slots = self._slot_holders.get(pool_key)
            if slots is None:
                return
            for sid in allowed:
                if slots.get(sid) == owner_id:
                    del slots[sid]
            if not slots:
                del self._slot_holders[pool_key]

    def active_holders(self, domain: str | None = None) -> tuple[str, ...]:
        """Return a snapshot of active holder owner IDs, optionally filtered by domain."""
        with self._lock:
            holders: list[str] = []
            for (entry_domain, _), owner_id in self._whole_pool_holders.items():
                if domain is None or entry_domain == domain:
                    holders.append(owner_id)
            for (entry_domain, _), slots in self._slot_holders.items():
                if domain is None or entry_domain == domain:
                    holders.extend(slots.values())
            return tuple(dict.fromkeys(holders))


@dataclass
class RunQuotaScope:
    """Run-scoped isolation container holding all four orthogonal quota dimensions."""

    run_id: str
    search: SearchFrontierQuota
    model: ModelEndpointPool
    compute: ComputeSandboxPool
    exclusive: ExclusiveResourceQuota | None = None
    logical_mutex: LogicalMutexPool = field(default_factory=LogicalMutexPool)
    _last_bottleneck: dict[str, object] = field(default_factory=dict)

    def apply_resolved(self, resolved: ResolvedSchedulingConfig) -> None:
        """Update quota caps in-place while preserving leases, probes, and AIMD backoff state."""
        self.search.set_max_frontier(resolved.search_frontier)
        self.model.set_role_limit("worker", resolved.model_worker_limit)
        self.model.set_role_limit("target", resolved.model_target_limit)
        self.model.configure_backoff(
            aimd_enabled=resolved.model_aimd_enabled,
            base_backoff_sec=resolved.model_base_backoff_sec,
            max_backoff_sec=resolved.model_max_backoff_sec,
        )
        self.compute.configure_limits(
            max_slots=resolved.compute_slots,
            cpu_quota_cores=resolved.compute_cpu_cores,
            memory_limit_mb=resolved.compute_memory_mb,
        )
        if self.exclusive is not None:
            self.exclusive.allowed_ids = resolved.exclusive_devices
        elif resolved.exclusive_devices is not None:
            self.exclusive = ExclusiveResourceQuota(allowed_ids=resolved.exclusive_devices)

    def diagnose_bottleneck(self, *, now: float | None = None) -> dict[str, object]:
        """Return human-readable attribution explaining which quota dimension constrains throughput."""
        model_snap = self.model.snapshot(now=now)
        throttled = [
            item for item in model_snap.values() if item["in_backoff"] or item["active"] >= item["current_limit"]
        ]
        if throttled:
            item = throttled[0]
            role = item["role"]
            if item["in_backoff"]:
                summary = f"model.{role} (429 backoff {item['backoff_remaining_sec']:.1f}s)"
            else:
                summary = f"model.{role} ({item['active']}/{item['current_limit']} active)"
            return {
                "primary_bottleneck": f"model.{role}",
                "wait_reason": "model_rate_limit",
                "summary": summary,
                "dimensions": {
                    "search": {"active": self.search.active_count, "max": self.search.max_frontier},
                    "model": model_snap,
                    "compute": {"active": self.compute.active_count, "max": self.compute.max_slots},
                },
            }
        if self.compute.active_count >= self.compute.max_slots:
            return {
                "primary_bottleneck": "compute",
                "wait_reason": "compute_quota",
                "summary": f"compute ({self.compute.active_count}/{self.compute.max_slots} busy)",
                "dimensions": {
                    "search": {"active": self.search.active_count, "max": self.search.max_frontier},
                    "model": model_snap,
                    "compute": {"active": self.compute.active_count, "max": self.compute.max_slots},
                },
            }
        if self.search.is_full:
            return {
                "primary_bottleneck": "search",
                "wait_reason": "frontier_full",
                "summary": f"search.frontier ({self.search.active_count}/{self.search.max_frontier} full)",
                "dimensions": {
                    "search": {"active": self.search.active_count, "max": self.search.max_frontier},
                    "model": model_snap,
                    "compute": {"active": self.compute.active_count, "max": self.compute.max_slots},
                },
            }
        if self.exclusive is not None and self.exclusive.lease_manager is not None:
            busy_summary = self.exclusive.lease_manager.busy_summary()
            if busy_summary:
                return {
                    "primary_bottleneck": "exclusive",
                    "wait_reason": "resource_lease_busy",
                    "summary": busy_summary,
                    "dimensions": {
                        "search": {"active": self.search.active_count, "max": self.search.max_frontier},
                        "model": model_snap,
                        "compute": {"active": self.compute.active_count, "max": self.compute.max_slots},
                        "exclusive": busy_summary,
                    },
                }
        return {
            "primary_bottleneck": "none",
            "wait_reason": None,
            "summary": "idle / unthrottled",
            "dimensions": {
                "search": {"active": self.search.active_count, "max": self.search.max_frontier},
                "model": model_snap,
                "compute": {"active": self.compute.active_count, "max": self.compute.max_slots},
            },
        }
