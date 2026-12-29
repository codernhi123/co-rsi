# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Single-threaded coordinator with 4-stage lifecycle, dual clocks, 4-D quotas, and ExecutionDriver SPI."""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Mapping
from concurrent.futures import CancelledError
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from weakref import WeakKeyDictionary, ref

from corsi.substrate.execution.lifecycle import ClockBudget, ExecutionLifecycle, ExecutionStage, WaitReason
from corsi.substrate.execution.retry_policy import CancelToken, InfeasibleRequestError, RetryPolicy
from corsi.substrate.leasing.probe_spi import ProbeError, ResourceBusyError, ResourceRequest
from corsi.substrate.metering.llm_meter import BudgetExhausted
from corsi.substrate.storage.run_events import event_context, flush_observations
from corsi.substrate.telemetry.runtime_logging import emit

from .config_mapping import build_run_quota_scope, resolve_scheduling_config
from .quotas import RunQuotaScope

_LOGGER = logging.getLogger(__name__)

if TYPE_CHECKING:
    from corsi.substrate.execution.driver import ExecutionDriver, ExecutionHandle
    from corsi.substrate.leasing.sqlite_ledger import SqliteLedger


@dataclass
class ExecutionRequest:
    args: tuple
    kwargs: dict
    driver: ExecutionDriver | None = None
    driver_spec: Mapping[str, object] | None = None


# Scheduling-only metadata attached to `ExecutionRequest.kwargs` (e.g. by `ManagedEvaluation.iterate`
# for 4-D AIMD model quotas or exclusive device leases) that must be stripped before calling the
# non-driver supervisor `kernel.executor.iterate(*args, **executor_kwargs)`.
_SCHEDULER_METADATA_KWARGS = frozenset({"model_endpoint", "resource_request"})


@dataclass
class _Execution:
    request: ExecutionRequest
    owner: object = None
    iterator: object = None
    done: bool = False
    result: object = None
    error: BaseException | None = None
    busy: bool = False
    suspended: bool = False
    lifecycle: ExecutionLifecycle | None = None
    owner_id: str | None = None
    lease_generation: int | None = None
    driver_handle: ExecutionHandle | None = None
    model_endpoint: tuple[str, str, str] | None = None
    model_acquired: bool = False
    driver_dirty: bool = False
    resource_request: ResourceRequest | None = None
    resource_lease_gen: int | None = None
    logical_resource_acquired: bool = False
    assigned_resources: tuple[str, ...] = ()


@dataclass
class CallBatch:
    factories: list
    limit: int


@dataclass(eq=False)
class _CallCompletion:
    order: int | None = None
    value: object = None
    error: BaseException | None = None

    def done(self):
        return self.order is not None

    def result(self):
        if not self.done():
            raise RuntimeError("Managed call is still pending")
        if self.error is not None:
            raise self.error
        return self.value


@dataclass(eq=False)
class CallHandle:
    """An in-process handle for a single managed submission."""

    key: str
    _completion: _CallCompletion = field(repr=False)

    def done(self):
        return self._completion.done()

    def result(self):
        """Return the finished value or raise the recorded failure."""
        return self._completion.result()


@dataclass(eq=False)
class _Group:
    limit: int
    failure: BaseException | None = None


@dataclass(eq=False)
class _Call:
    key: str
    iterator: object
    context: dict
    group: _Group
    parent: _Call | None
    completion: _CallCompletion = field(default_factory=_CallCompletion)
    admitted: bool = False
    execution: _Execution | None = None
    children: tuple[_Call, ...] | None = None
    busy: bool = False
    lent: bool = False
    cancel_requested: bool = False
    settle_cancelled: bool = False

    def cancelled(self):
        return self.cancel_requested or (self.parent is not None and self.parent.cancelled())

    def uses_slot(self):
        return self.admitted and not self.lent and self.children is None


def _extract_model_endpoint(request: ExecutionRequest) -> tuple[str, str, str] | None:
    endpoint = request.kwargs.get("model_endpoint")
    if isinstance(endpoint, tuple) and len(endpoint) == 3:
        return (str(endpoint[0]), str(endpoint[1]), str(endpoint[2]))
    model = request.kwargs.get("model")
    if isinstance(model, Mapping):
        inner = model.get("model")
        spec = inner if isinstance(inner, Mapping) else model
        client = spec.get("client")
        client_cfg = client.get("config") if isinstance(client, Mapping) else None
        if not isinstance(client_cfg, Mapping):
            client_cfg = {}
        provider = str(
            spec.get("provider")
            or client_cfg.get("provider")
            or client_cfg.get("client_provider")
            or model.get("provider")
            or "default"
        )
        url = str(
            client_cfg.get("api_base")
            or client_cfg.get("base_url")
            or spec.get("api_base")
            or spec.get("base_url")
            or "default"
        )
        role = str(spec.get("role") or model.get("role") or "worker")
        return (provider, url, role)
    return None


def _positive_finite(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        val = float(value)
        if math.isfinite(val) and val > 0:
            return val
    return None


def _extract_rate_limit_signal(source: object) -> tuple[bool, float | None]:
    if isinstance(source, Mapping):
        facts = source.get("facts")
        facts_map = facts if isinstance(facts, Mapping) else {}
        http_status = source.get("http_status")
        if http_status is None:
            http_status = facts_map.get("http_status")
        rate_limited = (
            http_status == 429
            or bool(source.get("rate_limited"))
            or bool(facts_map.get("rate_limited"))
        )
        for raw_wait in (
            source.get("retry_after"),
            source.get("wait"),
            facts_map.get("retry_after"),
            facts_map.get("wait"),
        ):
            retry_after = _positive_finite(raw_wait)
            if retry_after is not None:
                return rate_limited, retry_after
        return rate_limited, None
    if isinstance(source, BaseException):
        facts = getattr(source, "facts", None)
        facts_map = facts if isinstance(facts, Mapping) else {}
        http_status = getattr(source, "status_code", None)
        if http_status is None:
            http_status = getattr(source, "http_status", None)
        if http_status is None:
            http_status = facts_map.get("http_status")
        rate_limited = (
            http_status == 429
            or bool(getattr(source, "rate_limited", False))
            or bool(facts_map.get("rate_limited"))
        )
        for raw_wait in (
            getattr(source, "retry_after", None),
            getattr(source, "wait", None),
            facts_map.get("retry_after"),
            facts_map.get("wait"),
        ):
            retry_after = _positive_finite(raw_wait)
            if retry_after is not None:
                return rate_limited, retry_after
        return rate_limited, None
    return False, None


class Coordinator:
    """Single-process cooperative scheduler: 4-stage lifecycle, dual clocks, 4-D quotas, ExecutionDriver."""

    def __init__(
        self,
        kernel,
        *,
        scheduling: Mapping[str, object] | None = None,
        quota_scope: RunQuotaScope | None = None,
        ledger: SqliteLedger | None = None,
        retry_policy: RetryPolicy | None = None,
        cancel_token: CancelToken | None = None,
        clock_budget: ClockBudget | None = None,
        clock=time.monotonic,
    ):
        self.kernel = kernel
        resolved = resolve_scheduling_config(scheduling)
        if quota_scope is None:
            archive = getattr(kernel, "archive", None)
            run_id = archive.run_id if archive is not None else "standalone"
            quota_scope = build_run_quota_scope(run_id, resolved)
        self.quota_scope = quota_scope
        self.ledger = ledger
        self.retry_policy = retry_policy or RetryPolicy()
        self.cancel_token = cancel_token or CancelToken()
        self.clock_budget = clock_budget or resolved.clock_budget
        self._explicit_clock_budget = (clock_budget is not None) or resolved.explicit_clock_budget
        self._clock = clock
        self._owner_id = f"coordinator-{id(self)}"
        self.executions: list[_Execution] = []
        self.lifecycles: dict[str, ExecutionLifecycle] = {}
        self.calls: dict[_CallCompletion, _Call] = {}
        self._handle_completions: WeakKeyDictionary[CallHandle, ref[_CallCompletion]] = WeakKeyDictionary()
        self._admitted: set[_Call] = set()
        self.current: _Execution | None = None
        self.failure: BaseException | None = None
        self._current_call: _Call | None = None
        self._completion = 0
        self._active_keys: set[tuple[str, str]] = set()

    @property
    def search_limit(self) -> int:
        return self.quota_scope.search.max_frontier

    @search_limit.setter
    def search_limit(self, value: int) -> None:
        self.quota_scope.search.max_frontier = value

    @property
    def compute_limit(self) -> int:
        return self.quota_scope.compute.max_slots

    @compute_limit.setter
    def compute_limit(self, value: int) -> None:
        self.quota_scope.compute.max_slots = value

    def execution_lifecycle(self, execution_id: str) -> ExecutionLifecycle | None:
        return self.lifecycles.get(execution_id)

    def apply_resolved_config(self, resolved) -> None:
        """Apply hotfix-reloaded scheduling quotas and clock budget in place."""
        self.quota_scope.apply_resolved(resolved)
        self.clock_budget = resolved.clock_budget
        self._explicit_clock_budget = resolved.explicit_clock_budget

    def bottleneck_summary(self) -> dict[str, object]:
        return self.quota_scope.diagnose_bottleneck(now=self._clock())

    def suspend_execution(self, execution_id: str, reason: WaitReason) -> None:
        lifecycle = self.lifecycles.get(execution_id)
        if lifecycle is not None and lifecycle.stage == ExecutionStage.RUNNING:
            lifecycle.suspend(reason)
            self.quota_scope.compute.suspend(execution_id)
            for work in self.executions:
                if work.request.args[0] == execution_id:
                    work.suspended = True
                    self._ledger_transition(work, ExecutionStage.RUNNING, wait_reason=reason)
                    break

    def resume_execution(self, execution_id: str) -> None:
        lifecycle = self.lifecycles.get(execution_id)
        if lifecycle is not None and lifecycle.stage == ExecutionStage.RUNNING:
            lifecycle.resume()
            self.quota_scope.compute.resume(execution_id)
            for work in self.executions:
                if work.request.args[0] == execution_id:
                    work.suspended = False
                    self._ledger_transition(work, ExecutionStage.RUNNING)
                    break

    @contextmanager
    def logical_call(self, kind, key):
        identity = (kind, key)
        if identity in self._active_keys:
            raise ValueError(f"Managed {kind} is already running: {key}")
        self._active_keys.add(identity)
        try:
            yield
        finally:
            self._active_keys.remove(identity)

    def _ledger_enqueue(self, execution_id: str, *, wait_reason: str | None = None) -> None:
        if self.ledger is None:
            return
        self.ledger.enqueue_execution(execution_id, self.quota_scope.run_id, wait_reason=wait_reason)

    def _ledger_claim(self, work: _Execution) -> None:
        if self.ledger is None:
            return
        exec_id = work.request.args[0]
        ttl = max(30.0, self.clock_budget.wall_timeout_sec)
        work.owner_id = self._owner_id
        work.lease_generation = self.ledger.claim_execution(exec_id, self._owner_id, ttl_sec=ttl)

    def _ledger_transition(self, work: _Execution, stage: ExecutionStage, *, wait_reason: str | None = None) -> None:
        if self.ledger is None or work.lease_generation is None or work.owner_id is None:
            return
        exec_id = work.request.args[0]
        lifecycle = work.lifecycle
        driver_type = work.driver_handle.driver_type if work.driver_handle else None
        remote_ref = work.driver_handle.remote_ref if work.driver_handle else None
        self.ledger.transition_execution(
            exec_id,
            work.owner_id,
            work.lease_generation,
            state=stage.value,
            running_substate=lifecycle.running_substate.value if lifecycle and lifecycle.running_substate else None,
            teardown_substate=lifecycle.teardown_substate.value if lifecycle and lifecycle.teardown_substate else None,
            wait_reason=wait_reason,
            driver_type=driver_type,
            remote_ref=remote_ref,
            working_elapsed_sec=lifecycle.clock.working_elapsed if lifecycle else 0.0,
        )

    def _ledger_commit(
        self,
        work: _Execution,
        terminal_stage: ExecutionStage,
        *,
        error_reason: str | None = None,
    ) -> None:
        if self.ledger is None:
            return
        exec_id = work.request.args[0]
        lifecycle = work.lifecycle
        working = lifecycle.clock.working_elapsed if lifecycle else 0.0
        if work.lease_generation is not None and work.owner_id is not None:
            self.ledger.commit_execution(
                exec_id,
                work.owner_id,
                work.lease_generation,
                terminal_state=terminal_stage.value,
                working_elapsed_sec=working,
                error_reason=error_reason,
            )
        else:
            self.ledger.commit_unclaimed_terminal(
                exec_id,
                terminal_state=terminal_stage.value,
                wait_reason=lifecycle.wait_reason if lifecycle else None,
                error_reason=error_reason,
            )

    def _resolve_request_clock_budget(self, request: ExecutionRequest) -> ClockBudget:
        explicit_req = request.kwargs.get("clock_budget")
        if isinstance(explicit_req, ClockBudget):
            return explicit_req
        raw_timeout = request.kwargs.get("timeout")
        has_timeout = isinstance(raw_timeout, (int, float)) and not isinstance(raw_timeout, bool)
        if has_timeout and math.isfinite(raw_timeout) and raw_timeout > 0:
            timeout = float(raw_timeout)
        else:
            timeout = None
        raw_deadline = request.kwargs.get("deadline")
        has_deadline = isinstance(raw_deadline, (int, float)) and not isinstance(raw_deadline, bool)
        if has_deadline and math.isfinite(raw_deadline):
            remaining_wall = max(0.01, float(raw_deadline) - time.time())
        else:
            remaining_wall = None
        if timeout is None and remaining_wall is None:
            return self.clock_budget
        base = self.clock_budget
        if not self._explicit_clock_budget:
            working = timeout
            if remaining_wall is not None:
                wall = remaining_wall
                if working is not None:
                    working = min(working, wall)
            else:
                wall = max(working, base.wall_timeout_sec) if working is not None else base.wall_timeout_sec
            return ClockBudget(
                wall_timeout_sec=wall,
                working_timeout_sec=working,
                acquire_timeout_sec=base.acquire_timeout_sec,
                teardown_timeout_sec=base.teardown_timeout_sec,
            )
        wall = min(base.wall_timeout_sec, remaining_wall) if remaining_wall is not None else base.wall_timeout_sec
        working = base.working_timeout_sec
        if working is not None:
            working = min(working, timeout, wall) if timeout is not None else min(working, wall)
        return ClockBudget(
            wall_timeout_sec=wall,
            working_timeout_sec=working,
            acquire_timeout_sec=base.acquire_timeout_sec,
            teardown_timeout_sec=base.teardown_timeout_sec,
        )

    def _uses_hardware_exclusive(self, req: ResourceRequest) -> bool:
        """Return True when req should be routed to the configured hardware lease manager."""
        if req.logical:
            return False
        exclusive = self.quota_scope.exclusive
        return exclusive is not None and exclusive.lease_manager is not None

    def _submit(self, request: ExecutionRequest):
        owner = self._current_call
        if owner is not None:
            cancelled = request.kwargs.get("cancelled", lambda: False)
            request = ExecutionRequest(
                request.args,
                dict(
                    request.kwargs,
                    cancelled=lambda: owner.cancelled() or self.cancel_token.is_cancelled or cancelled(),
                ),
                driver=request.driver,
                driver_spec=request.driver_spec,
            )
        exec_id = request.args[0]
        per_req_budget = self._resolve_request_clock_budget(request)
        lifecycle = ExecutionLifecycle(exec_id, per_req_budget, clock_fn=self._clock)
        res_req = request.kwargs.get("resource_request")
        model_ep = _extract_model_endpoint(request)

        # Infeasible exclusive or logical mutex requests fail immediately without entering the waiting queue.
        if isinstance(res_req, ResourceRequest):
            exclusive = self.quota_scope.exclusive
            use_hw = self._uses_hardware_exclusive(res_req) and exclusive is not None
            check_exclusive_bounds = (
                not res_req.logical and exclusive is not None and not use_hw and res_req.domain in exclusive.probes
            )
            checker = (
                exclusive.check_feasible
                if (use_hw or check_exclusive_bounds) and exclusive is not None
                else self.quota_scope.logical_mutex.check_feasible
            )
            try:
                checker(res_req)
            except InfeasibleRequestError as exc:
                lifecycle.set_wait_reason("infeasible")
                self.lifecycles[exec_id] = lifecycle
                self._ledger_enqueue(exec_id, wait_reason="infeasible")
                work = _Execution(
                    request,
                    owner=owner,
                    lifecycle=lifecycle,
                    done=True,
                    error=exc,
                    resource_request=res_req,
                )
                self._complete_work_lifecycle(work, ExecutionStage.FAILED, error_reason=str(exc))
                self.executions.append(work)
                return work

        lifecycle.set_wait_reason("compute_quota" if self._active() >= self.compute_limit else None)
        self.lifecycles[exec_id] = lifecycle
        self._ledger_enqueue(exec_id)
        work = _Execution(
            request,
            owner=owner,
            lifecycle=lifecycle,
            model_endpoint=model_ep,
            resource_request=res_req if isinstance(res_req, ResourceRequest) else None,
        )
        self.executions.append(work)
        emit(
            "execution_queued",
            execution_id=exec_id,
            waiting=sum(w.iterator is None for w in self.executions),
            active=self._active(),
        )
        return work

    def execute(self, *args, **kwargs):
        if not self.calls and not self.executions:
            self.failure = None
        with self._lend_slots():
            work = self._submit(ExecutionRequest(args, kwargs))
            self._drive_until(lambda: work.done)
            if work.error is not None:
                raise work.error
            return work.result

    @contextmanager
    def _lend_slots(self):
        parent, call = self.current, self._current_call
        if call is not None:
            was_lent, call.lent = call.lent, True
        if parent is not None:
            was_suspended, parent.suspended = parent.suspended, True
            if parent.lifecycle is not None and parent.lifecycle.stage == ExecutionStage.RUNNING:
                parent.lifecycle.suspend("compute_quota")
            self.quota_scope.compute.suspend(parent.request.args[0])
            emit("execution_waiting_child", execution_id=parent.request.args[0], active=self._active())
        try:
            yield
        finally:
            self._drive_until(
                lambda: (
                    (parent is None or was_suspended or self._active() < self.compute_limit)
                    and (call is None or was_lent or self._slot_available(call.group))
                )
            )
            if parent is not None:
                parent.suspended = was_suspended
                if not was_suspended:
                    self.quota_scope.compute.resume(parent.request.args[0])
                    if parent.lifecycle is not None and parent.lifecycle.stage == ExecutionStage.RUNNING:
                        parent.lifecycle.resume()
                emit("execution_resumed", execution_id=parent.request.args[0], active=self._active())
            if call is not None:
                call.lent = was_lent

    def _drive_until(self, ready):
        while not ready():
            self.tick(ready)
            if not ready():
                time.sleep(0.01)

    def _active(self):
        return sum(not w.done and w.iterator is not None and not w.suspended for w in self.executions)

    def _is_work_cancelled(self, work: _Execution) -> bool:
        if self.cancel_token.is_cancelled:
            return True
        return work.owner is not None and work.owner.cancelled()

    def _release_work_quotas(
        self,
        work: _Execution,
        *,
        success: bool = True,
        rate_limited: bool = False,
        retry_after_sec: float | None = None,
        clear_endpoint: bool = True,
    ) -> ExecutionStage | None:
        """Release compute, model AIMD, and verified exclusive resource leases."""
        exec_id = work.request.args[0]
        self.quota_scope.compute.release(exec_id)
        if work.model_acquired and work.model_endpoint is not None:
            provider, url, role = work.model_endpoint
            self.quota_scope.model.release(
                provider,
                url,
                role,
                success=success,
                rate_limited=rate_limited,
                retry_after_sec=retry_after_sec,
                now=self._clock(),
            )
            work.model_acquired = False
        if clear_endpoint:
            work.model_endpoint = None
        if work.logical_resource_acquired:
            if work.resource_request is not None:
                self.quota_scope.logical_mutex.release(exec_id, work.resource_request)
            work.logical_resource_acquired = False
        if work.resource_lease_gen is not None and work.resource_request is not None:
            exclusive = self.quota_scope.exclusive
            if exclusive is not None and exclusive.lease_manager is not None:
                probe = exclusive.lease_manager.get_probe(work.resource_request.domain)
                clean = exclusive.lease_manager.release_after_verify(
                    exec_id,
                    self._owner_id,
                    work.resource_lease_gen,
                    probe,
                    teardown_timeout_sec=work.lifecycle.clock.budget.teardown_timeout_sec
                    if work.lifecycle
                    else 30.0,
                )
                work.resource_lease_gen = None
                if not clean:
                    return ExecutionStage.QUARANTINED
            work.resource_lease_gen = None
        return None

    def _complete_work_lifecycle(
        self,
        work: _Execution,
        terminal_stage: ExecutionStage,
        *,
        error_reason: str | None = None,
        success: bool = True,
        rate_limited: bool = False,
        retry_after_sec: float | None = None,
    ) -> None:
        lifecycle = work.lifecycle
        if lifecycle is not None and lifecycle.stage in (ExecutionStage.ACQUIRING, ExecutionStage.RUNNING):
            lifecycle.transition_to(ExecutionStage.TEARDOWN)
            self._ledger_transition(work, ExecutionStage.TEARDOWN)
            lifecycle.enter_verifying_release()
        quarantined = self._release_work_quotas(
            work,
            success=success,
            rate_limited=rate_limited,
            retry_after_sec=retry_after_sec,
        )
        if quarantined is not None or work.driver_dirty:
            terminal_stage = ExecutionStage.QUARANTINED
        if lifecycle is not None and lifecycle.stage in (ExecutionStage.TEARDOWN, ExecutionStage.QUEUED):
            lifecycle.transition_to(terminal_stage)
        self._ledger_commit(work, terminal_stage, error_reason=error_reason)

    @staticmethod
    def _make_driver_iterator(work: _Execution):
        driver = work.request.driver
        handle = work.driver_handle
        if driver is None or handle is None:
            raise RuntimeError("Driver iterator requires an active driver and handle")
        try:
            while True:
                status = driver.poll(handle)
                if not status.get("alive"):
                    dest = work.request.kwargs.get("artifacts_dir")
                    if dest:
                        artifacts = driver.fetch_artifacts(handle, str(dest))
                        status = dict(status, fetched_artifacts=artifacts)
                    if not driver.verify_clean(handle):
                        work.driver_dirty = True
                        raise RuntimeError(f"Execution {handle.execution_id} failed verify_clean")
                    return status
                yield None
        except GeneratorExit:
            driver.drain(handle, work.lifecycle.clock.budget.teardown_timeout_sec if work.lifecycle else 5.0)
            if not driver.verify_clean(handle):
                work.driver_dirty = True
            raise

    @staticmethod
    def _drain_and_verify_driver(work: _Execution) -> None:
        if work.iterator is not None:
            try:
                work.iterator.close()
            except Exception as exc:
                _LOGGER.debug("Driver iterator close raised during drain: %s", exc)
        elif work.driver_handle is not None and work.request.driver is not None:
            grace = work.lifecycle.clock.budget.teardown_timeout_sec if work.lifecycle else 5.0
            work.request.driver.drain(work.driver_handle, grace)
            if not work.request.driver.verify_clean(work.driver_handle):
                work.driver_dirty = True

    def _enforce_timeout(self, work: _Execution) -> bool:
        """Check DualClock timeout; drain & transition to TimedOut/Quarantined if expired."""
        lifecycle = work.lifecycle
        if lifecycle is None:
            return False
        cause = lifecycle.clock.check_timeout()
        if cause is None:
            return False
        reason = f"Execution exceeded {cause}"
        self._drain_and_verify_driver(work)
        work.result = {
            "execution_id": work.request.args[0],
            "status": "timeout",
            "timed_out": True,
            "timeout_cause": cause,
            "reason": reason,
            "retryable": False,
        }
        work.done = True
        self._complete_work_lifecycle(work, ExecutionStage.TIMED_OUT, error_reason=reason, success=False)
        return True

    def _dispatch_queued_work(self, work: _Execution) -> bool:
        """Admit queued _Execution across 4-D quotas and start driver/executor."""
        exec_id = work.request.args[0]
        if self._is_work_cancelled(work):
            work.result = dict(
                execution_id=exec_id,
                status="failed",
                reason="cancelled before dispatch",
                cancelled=True,
                retryable=False,
            )
            self._complete_work_lifecycle(work, ExecutionStage.CANCELLED, error_reason="cancelled before dispatch")
            work.done = True
            return False
        if self.failure is not None:
            work.error, work.done = self.failure, True
            self._complete_work_lifecycle(work, ExecutionStage.FAILED, error_reason=str(self.failure), success=False)
            return False
        stop = self.kernel.stop_reason() if self.kernel is not None else None
        if stop:
            work.error, work.done = BudgetExhausted(stop), True
            self._complete_work_lifecycle(work, ExecutionStage.CANCELLED, error_reason=stop)
            return False
        if self._active() >= self.compute_limit:
            if work.lifecycle is not None:
                work.lifecycle.set_wait_reason("compute_quota")
            return False

        # Dimension 3: Compute sandbox slot.
        if not self.quota_scope.compute.try_acquire(exec_id):
            if work.lifecycle is not None:
                work.lifecycle.set_wait_reason("compute_quota")
            return False

        # Dimension 2: Model Endpoint Pool (with AIMD 429 isolation).
        if work.model_endpoint is not None and not work.model_acquired:
            provider, url, role = work.model_endpoint
            ok, wait_reason, _ = self.quota_scope.model.try_acquire(provider, url, role, now=self._clock())
            if not ok:
                self.quota_scope.compute.release(exec_id)
                if work.lifecycle is not None:
                    work.lifecycle.set_wait_reason(wait_reason or "model_rate_limit")
                return False
            work.model_acquired = True

        # Enter ACQUIRING before exclusive lease acquire and launch preparation.
        if work.lifecycle is not None and work.lifecycle.stage == ExecutionStage.QUEUED:
            work.lifecycle.transition_to(ExecutionStage.ACQUIRING)
        if work.lease_generation is None:
            self._ledger_claim(work)
            if work.lifecycle is not None:
                self._ledger_transition(work, ExecutionStage.ACQUIRING)

        # Dimension 4: Exclusive Resource Pool (hardware lease or logical mutex).
        if work.resource_request is not None:
            if self._uses_hardware_exclusive(work.resource_request):
                if work.resource_lease_gen is None:
                    exclusive = self.quota_scope.exclusive
                    if exclusive is not None and exclusive.lease_manager is not None:
                        try:
                            gen, assigned = exclusive.lease_manager.acquire(
                                exec_id,
                                self._owner_id,
                                work.resource_request,
                                ttl_sec=max(60.0, self.clock_budget.wall_timeout_sec),
                            )
                        except ResourceBusyError:
                            self._release_work_quotas(work, success=False, clear_endpoint=False)
                            if work.lifecycle is not None:
                                work.lifecycle.set_wait_reason("resource_lease_busy")
                                self._ledger_transition(
                                    work, ExecutionStage.ACQUIRING, wait_reason="resource_lease_busy"
                                )
                            return False
                        except (InfeasibleRequestError, ProbeError) as exc:
                            work.error, work.done = exc, True
                            self._complete_work_lifecycle(
                                work, ExecutionStage.FAILED, error_reason=str(exc), success=False
                            )
                            return False
                        work.resource_lease_gen = gen
                        work.assigned_resources = assigned
            elif not work.logical_resource_acquired:
                try:
                    acquired = self.quota_scope.logical_mutex.try_acquire(exec_id, work.resource_request)
                except InfeasibleRequestError as exc:
                    work.error, work.done = exc, True
                    self._complete_work_lifecycle(work, ExecutionStage.FAILED, error_reason=str(exc), success=False)
                    return False
                if not acquired:
                    self._release_work_quotas(work, success=False, clear_endpoint=False)
                    if work.lifecycle is not None:
                        work.lifecycle.set_wait_reason("resource_lease_busy")
                        self._ledger_transition(work, ExecutionStage.ACQUIRING, wait_reason="resource_lease_busy")
                    return False
                work.logical_resource_acquired = True

        # Launch during ACQUIRING so launch failures roll back quotas and commit ledger cleanly.
        try:
            if work.request.driver is not None:
                driver = work.request.driver
                spec = dict(work.request.driver_spec or {})
                spec.setdefault("execution_id", exec_id)
                if work.assigned_resources:
                    env = dict(spec.get("env") or {})
                    env["CORSI_ASSIGNED_DEVICES"] = ",".join(work.assigned_resources)
                    spec["env"] = env
                work.driver_handle = driver.launch(spec)
                if work.lifecycle is not None:
                    self._ledger_transition(work, ExecutionStage.ACQUIRING)
                work.iterator = self._make_driver_iterator(work)
            else:
                executor_kwargs = {
                    key: val for key, val in work.request.kwargs.items() if key not in _SCHEDULER_METADATA_KWARGS
                }
                if work.assigned_resources:
                    env = dict(executor_kwargs.get("environment") or {})
                    env["CORSI_ASSIGNED_DEVICES"] = ",".join(work.assigned_resources)
                    executor_kwargs["environment"] = env
                work.iterator = self.kernel.executor.iterate(*work.request.args, **executor_kwargs)
        except BaseException as exc:
            work.error, work.done = exc, True
            rate_limited, retry_after_sec = _extract_rate_limit_signal(exc)
            self._complete_work_lifecycle(
                work,
                ExecutionStage.FAILED,
                error_reason=str(exc),
                success=False,
                rate_limited=rate_limited,
                retry_after_sec=retry_after_sec,
            )
            return False

        if work.lifecycle is not None:
            work.lifecycle.transition_to(ExecutionStage.RUNNING)
            self._ledger_transition(work, ExecutionStage.RUNNING)
        return True

    def tick(self, ready=lambda: False):
        flush_observations()
        for work in list(self.executions):
            if ready():
                break
            if work.done or work.busy or work.suspended:
                continue
            if work.iterator is None:
                if self._enforce_timeout(work):
                    if work.done:
                        self._advance_calls(ready)
                    continue
                if not self._dispatch_queued_work(work):
                    if work.done:
                        self._advance_calls(ready)
                    continue
            elif work.request.driver is not None and self._is_work_cancelled(work):
                self._drain_and_verify_driver(work)
                work.result = {
                    "execution_id": work.request.args[0],
                    "status": "failed",
                    "reason": self.cancel_token.reason or "cancelled",
                    "cancelled": True,
                    "retryable": False,
                }
                work.done = True
                self._complete_work_lifecycle(
                    work,
                    ExecutionStage.CANCELLED,
                    error_reason=work.result["reason"],
                    success=False,
                )
                self._advance_calls(ready)
                continue
            previous, self.current = self.current, work
            parent, self._current_call = self._current_call, work.owner
            context = event_context.get() if work.owner is None else work.owner.context
            token = event_context.set(dict(context))
            work.busy = True
            try:
                next(work.iterator)
            except StopIteration as end:
                work.result, work.done = end.value, True
                res = end.value if isinstance(end.value, dict) else {}
                status = res.get("status", "completed")
                rate_limited, retry_after_sec = _extract_rate_limit_signal(res)
                if res.get("cancelled"):
                    terminal = ExecutionStage.CANCELLED
                elif status == "completed":
                    terminal = ExecutionStage.COMPLETED
                elif status == "timeout":
                    terminal = ExecutionStage.TIMED_OUT
                else:
                    terminal = ExecutionStage.FAILED
                self._complete_work_lifecycle(
                    work,
                    terminal,
                    error_reason=res.get("reason"),
                    success=(status == "completed"),
                    rate_limited=rate_limited,
                    retry_after_sec=retry_after_sec,
                )
                emit("execution_finished", execution_id=work.request.args[0], active=self._active())
            except BaseException as exc:
                work.error, work.done = exc, True
                rate_limited, retry_after_sec = _extract_rate_limit_signal(exc)
                self._complete_work_lifecycle(
                    work,
                    ExecutionStage.FAILED,
                    error_reason=str(exc),
                    success=False,
                    rate_limited=rate_limited,
                    retry_after_sec=retry_after_sec,
                )
            finally:
                work.busy = False
                self.current = previous
                self._current_call = parent
                event_context.reset(token)
            if not work.done:
                self._enforce_timeout(work)
            if work.done:
                self._advance_calls(ready)
        self.executions[:] = [work for work in self.executions if not work.done]
        self._advance_calls(ready)

    def _finish(self, call, *, value=None, error=None):
        if call.cancel_requested and (error is None or isinstance(error, BudgetExhausted)):
            error = CancelledError(call.key)
        if error is not None and not isinstance(error, CancelledError):
            call.group.failure = call.group.failure or error
            self.failure = self.failure or error
        self._completion += 1
        call.completion.order, call.completion.value, call.completion.error = self._completion, value, error
        self._admitted.discard(call)
        self.quota_scope.search.release(call.key)
        del self.calls[call.completion]

    def _slot_available(self, group):
        slots = [item for item in self._admitted if item.uses_slot()]
        return len(slots) < self.search_limit and sum(item.group is group for item in slots) < group.limit

    def _advance_calls(self, ready):
        for call in list(self.calls.values()):
            if ready():
                break
            if call.completion.done() or call.busy:
                continue
            if not call.admitted:
                if (call.cancel_requested and not call.settle_cancelled) or call.group.failure is not None:
                    self._finish(call, error=call.group.failure)
                    continue
                if not self._slot_available(call.group):
                    continue
                call.admitted = True
                self._admitted.add(call)
                self.quota_scope.search.try_acquire(call.key)
            if call.execution is not None and not call.execution.done:
                continue
            if call.children is not None:
                if not all(child.completion.done() for child in call.children):
                    continue
                if not self._slot_available(call.group):
                    continue
            call.busy = True
            previous, self.current = self.current, None
            parent, self._current_call = self._current_call, call
            token = event_context.set(call.context)
            try:
                if call.children is not None:
                    children, call.children = call.children, None
                    error = next((child.completion.error for child in children if child.completion.error), None)
                    request = (
                        call.iterator.throw(error)
                        if error is not None
                        else call.iterator.send(tuple(child.completion.value for child in children))
                    )
                elif call.execution is None:
                    request = next(call.iterator)
                elif call.execution.error is not None:
                    request = call.iterator.throw(call.execution.error)
                else:
                    request = call.iterator.send(call.execution.result)
                if isinstance(request, ExecutionRequest):
                    call.execution = self._submit(request)
                elif isinstance(request, CallBatch):
                    call.execution = None
                    call.children = self._submit_batch(request.factories, request.limit)
                else:
                    raise TypeError("Managed call yielded an invalid scheduling request")
            except StopIteration as end:
                self._finish(call, value=end.value)
            except BaseException as exc:
                self._finish(call, error=exc)
            finally:
                call.busy = False
                self.current = previous
                self._current_call = parent
                event_context.reset(token)

    def submit(self, key, factory, *, context=None, group=None, settle_cancelled=False):
        call = self._queue_call(key, factory, context=context, group=group, settle_cancelled=settle_cancelled)
        handle = CallHandle(key, call.completion)
        self._handle_completions[handle] = ref(call.completion)
        return handle

    def _queue_call(self, key, factory, *, context=None, group=None, settle_cancelled=False):
        if not self.calls and not self.executions:
            self.failure = None
        call = _Call(
            key,
            factory(),
            dict(event_context.get() if context is None else context),
            group or _Group(self.search_limit),
            self._current_call,
            cancel_requested=settle_cancelled,
            settle_cancelled=settle_cancelled,
        )
        self.calls[call.completion] = call
        return call

    def _submit_batch(self, factories, limit, contexts=None):
        group = _Group(self.search_limit if limit is None else limit)
        return tuple(
            self._queue_call(str(index), factory, context=contexts[index] if contexts else None, group=group)
            for index, factory in enumerate(factories)
        )

    def _handle_completion(self, handle):
        if isinstance(handle, CallHandle):
            reference = self._handle_completions.get(handle)
            if reference is not None:
                completion = reference()
                if completion is not None:
                    return completion
        raise ValueError("Expected a handle from this run")

    def wait_any(self, handles):
        return self.wait_completed(handles)[0]

    def wait_completed(self, handles):
        handles = tuple(handles)
        if not handles:
            raise ValueError("Expected at least one managed handle")
        tracked = tuple((handle, self._handle_completion(handle)) for handle in handles)
        with self._lend_slots():
            self._drive_until(lambda: any(completion.done() for _, completion in tracked))
        finished = (item for item in tracked if item[1].done())
        return tuple(handle for handle, _ in sorted(finished, key=lambda item: item[1].order))

    def cancel(self, handle):
        completion = self._handle_completion(handle)
        if completion.done():
            return False
        call = self.calls[completion]
        if call.cancel_requested:
            return False
        call.cancel_requested = True
        if not call.admitted:
            self._finish(call)
        return True

    def cancel_all(self, reason: str = "cancelled") -> None:
        self.cancel_token.cancel(reason)
        for call in list(self.calls.values()):
            if not call.completion.done() and not call.cancel_requested:
                call.cancel_requested = True
                if not call.admitted:
                    self._finish(call)

    def run_calls(self, factories, *, limit=None, contexts=None):
        calls = self._submit_batch(factories, limit, contexts)
        try:
            with self._lend_slots():
                self._drive_until(lambda: all(call.completion.done() for call in calls))
        except BaseException:
            self._close_calls(calls)
            raise
        if calls and calls[0].group.failure is not None:
            raise calls[0].group.failure
        return tuple(call.completion.result() for call in calls)

    def cancellation_requested(self):
        if self.cancel_token.is_cancelled:
            return True
        call = self._current_call
        return call is not None and call.cancelled()

    def require_idle(self):
        if self.calls or self.executions:
            raise ValueError("Wait for outstanding managed handles before finishing the run")

    def _close_execution(self, work):
        if work not in self.executions:
            return None
        try:
            if work.iterator is not None:
                work.iterator.close()
            elif work.driver_handle is not None and work.request.driver is not None:
                grace = work.lifecycle.clock.budget.teardown_timeout_sec if work.lifecycle else 5.0
                work.request.driver.drain(work.driver_handle, grace)
                if not work.request.driver.verify_clean(work.driver_handle):
                    work.driver_dirty = True
        except Exception as error:
            work.done = True
            self._complete_work_lifecycle(work, ExecutionStage.FAILED, error_reason=str(error), success=False)
            return error
        else:
            work.done = True
            self._complete_work_lifecycle(work, ExecutionStage.CANCELLED, error_reason="closed")
        finally:
            if work in self.executions:
                self.executions.remove(work)
        return None

    def _close_call(self, call):
        # Parent teardown can already have closed this child before its own
        # callback from the shutdown snapshot runs. Release each call once.
        if call.completion.done():
            return None
        error = self._close_calls(call.children or ())
        execution_error = self._close_execution(call.execution)
        error = error or execution_error
        try:
            call.iterator.close()
        except Exception as closing_error:
            error = error or closing_error
        self._finish(call, error=error or CancelledError(call.key))
        return error

    def _close_calls(self, calls):
        failure = None
        for call in calls:
            if not call.completion.done():
                error = self._close_call(call)
                failure = failure or error
        return failure

    def drain(self):
        """Drain outstanding calls and executions without permanently closing the coordinator."""
        if not self.calls and not self.executions:
            return
        self._drain()

    def close(self):
        self.cancel_token.cancel("coordinator_closed")
        self._drain()

    def _drain(self):
        errors: list[BaseException] = []

        def _drain_call(call):
            err = self._close_call(call)
            if err is not None:
                errors.append(err)

        def _drain_exec(work):
            err = self._close_execution(work)
            if err is not None:
                errors.append(err)

        callbacks = [
            (lambda _rem, call=call: _drain_call(call))
            for call in tuple(self.calls.values())
        ] + [
            (lambda _rem, work=work: _drain_exec(work))
            for work in tuple(self.executions)
        ]
        completed_all, raised = self.cancel_token.bounded_drain(
            callbacks,
            timeout_sec=self.clock_budget.teardown_timeout_sec,
            clock=self._clock,
        )
        errors.extend(raised)
        if completed_all:
            remaining_error = self._close_calls(tuple(self.calls.values()))
            if remaining_error is not None:
                errors.append(remaining_error)
            for work in tuple(self.executions):
                err = self._close_execution(work)
                if err is not None:
                    errors.append(err)
        else:
            for work in tuple(self.executions):
                if work.done:
                    self.executions.remove(work)
                    continue
                if work.request.driver is not None and work.driver_handle is not None:
                    try:
                        work.request.driver.force_kill(work.driver_handle)
                    except Exception as exc:
                        errors.append(exc)
                work.result = dict(
                    execution_id=work.request.args[0],
                    status="failed",
                    reason="drain_timeout_force_cancelled",
                    cancelled=True,
                    retryable=False,
                )
                work.done = True
                self._complete_work_lifecycle(
                    work,
                    ExecutionStage.CANCELLED,
                    error_reason="drain_timeout_force_cancelled",
                    success=False,
                )
                if work in self.executions:
                    self.executions.remove(work)
            for call in tuple(self.calls.values()):
                if not call.completion.done():
                    self._finish(call, error=CancelledError(call.key))
        if errors:
            raise errors[0]
