# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Managed orthogonal operator execution, WorkStream dispatch and stage scoping."""

from __future__ import annotations

from types import MappingProxyType

from corsi.orchestration.capabilities import _resolve_direction, deterministic_rng
from corsi.orchestration.engine.batch import (
    _is_edit_op_spec,
    run_map_ops,
    run_select_final_on_val,
)
from corsi.orchestration.engine.compute import run_compute, run_compute_steps
from corsi.orchestration.engine.dispatch import (
    _BUSINESS_FAILURES,
    CallResult,
    _call_context,
    _check_submission_key,
    _is_work_started,
    _submit_evaluation,
    _submit_work_request,
    _validate_work_request,
)
from corsi.orchestration.engine.edit import run_edit, run_edit_steps
from corsi.orchestration.engine.rollout_retain import run_retain, run_rollout
from corsi.orchestration.engine.scoped import ScopedRuntime
from corsi.orchestration.engine.subprocess_common import _validate_resource_request
from corsi.orchestration.lifecycle import RuntimeLifecycleMixin
from corsi.substrate.storage.run_events import event_operation


class OrchestrationRuntime(RuntimeLifecycleMixin):
    """Single-track orchestration runtime exposing orthogonal primitives and RunState."""

    def __init__(self, kernel):
        self._kernel = kernel
        self._searches = set()
        self.operators = MappingProxyType(kernel.operators)

    @property
    def kernel(self):
        """Return the underlying Kernel instance for same-layer scoped views."""
        return self._kernel

    @property
    def open_streams(self):
        """Return the shared set of currently open WorkStream names."""
        return self._searches

    @property
    def run_id(self):
        return self._kernel.archive.run_id

    @property
    def scope_spec(self):
        """Return the run Scope from which composite stages derive narrower scopes."""
        return self._kernel.scope.spec

    @property
    def state(self):
        """Return the run-scoped five-in-one RunState facade."""
        return self._kernel.run_state

    @property
    def budget(self):
        """Return a read-only snapshot of metering budget state."""
        return self._kernel.budget_snapshot()

    def resolve_operators(self):
        """Instantiate bound operator specs (including filter lists and extended readonly roles)."""
        from corsi.kernel.evaluation.managed import construct

        resolved = {}
        for slot, spec in self._kernel.operators.items():
            if isinstance(spec, list):
                resolved[slot] = [construct(item) for item in spec]
            else:
                resolved[slot] = construct(spec)
        return resolved

    @staticmethod
    def resolve_exec_slot(slot: str) -> str:
        """Return the concrete execution slot name for a canonical slot."""
        return slot

    def operator_spec(self, slot: str):
        """Return the configured operator binding spec for a slot, if present."""
        return self._kernel.operators.get(slot)

    def train_task_ids(self) -> tuple[str, ...]:
        """Return Train split task IDs declared on the active Kernel."""
        return tuple(
            task.task_id
            for task in getattr(self._kernel, "tasks", ())
            if getattr(task, "split", "") == "train"
        )

    def optimization_direction(self, default: str = "maximize") -> str:
        """Return resolved optimization direction ('maximize' or 'minimize')."""
        return _resolve_direction(self._kernel, default=default)

    def rng(self, step_key: str):
        """Return a deterministic random.Random seeded from run_seed and step_key."""
        return deterministic_rng(int(self._kernel.config.get("run_seed", 0)), step_key)

    @event_operation
    def compute(
        self,
        key,
        operator,
        *,
        request,
        target_snapshot_id=None,
        slot=None,
        role=None,
        label=None,
        config_override=None,
        resource_request=None,
    ):
        """Run a managed ReadOperator (or Filter sequence) via orthogonal primitives."""
        return run_compute(
            self._kernel,
            key,
            operator,
            request=request,
            target_snapshot_id=target_snapshot_id,
            slot=slot,
            role=role,
            label=label,
            config_override=config_override,
            resource_request=resource_request,
        )

    @event_operation
    def submit_compute(
        self,
        key,
        operator,
        *,
        request,
        target_snapshot_id=None,
        slot=None,
        role=None,
        label=None,
        config_override=None,
        resource_request=None,
        settle_cancelled=False,
    ):
        """Queue a managed ReadOperator call and return its coordinator handle."""
        _check_submission_key(key)
        _validate_resource_request(resource_request)

        def _steps():
            try:
                value = yield from run_compute_steps(
                    self._kernel,
                    key,
                    operator,
                    request=request,
                    target_snapshot_id=target_snapshot_id,
                    slot=slot,
                    role=role,
                    label=label,
                    config_override=config_override,
                    resource_request=resource_request,
                )
            except _BUSINESS_FAILURES as exc:
                return CallResult(key, error=exc)
            return CallResult(key, value=value)

        return self._kernel.coordinator.submit(
            key,
            _steps,
            context=_call_context(self._kernel, key),
            settle_cancelled=settle_cancelled,
        )

    @event_operation
    def edit(
        self,
        key,
        base_snapshot,
        editor,
        *,
        request,
        origin_parent_id=None,
        scope_override=None,
        slot="optimize",
        label=None,
        config_override=None,
    ):
        """Run an EditOperator in an isolated workspace and record a scratch candidate."""
        return run_edit(
            self._kernel,
            key,
            base_snapshot,
            editor,
            request=request,
            origin_parent_id=origin_parent_id,
            scope_override=scope_override,
            slot=slot,
            label=label,
            config_override=config_override,
        )

    @event_operation
    def submit_edit(
        self,
        key,
        base_snapshot,
        editor,
        *,
        request,
        origin_parent_id=None,
        scope_override=None,
        slot="optimize",
        label=None,
        config_override=None,
        settle_cancelled=False,
    ):
        """Queue a managed EditOperator call and return its coordinator handle."""
        _check_submission_key(key)

        def _steps():
            try:
                value = yield from run_edit_steps(
                    self._kernel,
                    key,
                    base_snapshot,
                    editor,
                    request=request,
                    origin_parent_id=origin_parent_id,
                    scope_override=scope_override,
                    slot=slot,
                    label=label,
                    config_override=config_override,
                )
            except _BUSINESS_FAILURES as exc:
                return CallResult(key, error=exc)
            return CallResult(key, value=value)

        return self._kernel.coordinator.submit(
            key,
            _steps,
            context=_call_context(self._kernel, key),
            settle_cancelled=settle_cancelled,
        )

    @event_operation
    def rollout(
        self,
        key,
        snapshot_id,
        *,
        plan=None,
        task_ids=None,
        task_pool=None,
        repetitions=None,
        seed=None,
        temperature=None,
        grade=True,
        capture_rl_tokens=False,
        label=None,
        attempt=None,
    ):
        """Run exploration sampling on Train only and attach scores to RunState."""
        return run_rollout(
            self._kernel,
            key,
            snapshot_id,
            plan=plan,
            task_ids=task_ids,
            task_pool=task_pool,
            repetitions=repetitions,
            seed=seed,
            temperature=temperature,
            grade=grade,
            capture_rl_tokens=capture_rl_tokens,
            label=label,
            attempt=attempt,
        )

    @event_operation
    def retain(
        self,
        key,
        snapshot_id,
        *,
        parents,
        kind="promoted",
        evidence_ids=(),
        reason="",
    ):
        """Promote a scratch candidate to tier='retained' in-place and upgrade its pin."""
        return run_retain(
            self._kernel,
            key,
            snapshot_id,
            parents=parents,
            kind=kind,
            evidence_ids=evidence_ids,
            reason=reason,
        )

    @event_operation
    def work_stream(self, name, initial=(), *, window_size=None, max_staleness=None):
        """Open or recover a business-stateless durable WorkStream."""
        from corsi.kernel.scheduling.stream import WorkStream

        return WorkStream(
            name,
            initial,
            kernel=self._kernel,
            open_streams=self.open_streams,
            submit_work=lambda work_key, request, settle: _submit_work_request(
                self, self._kernel, work_key, request, settle
            ),
            is_started=lambda managed_key, request: _is_work_started(self._kernel, managed_key, request),
            validate_request=lambda request: _validate_work_request(self, request),
            window_size=window_size,
            max_staleness=max_staleness,
        )

    @staticmethod
    def _qualify_op_key(key: str) -> str:
        return key

    def _op_spec_steps(self, spec):
        if _is_edit_op_spec(spec):
            return (
                yield from run_edit_steps(
                    self._kernel,
                    spec.key,
                    spec.base_snapshot_id,
                    spec.operator,
                    request=spec.request,
                    origin_parent_id=spec.origin_parent_id,
                    slot=spec.slot or "optimize",
                    label=spec.label,
                    config_override=spec.config_override,
                )
            )
        return (
            yield from run_compute_steps(
                self._kernel,
                spec.key,
                spec.operator,
                request=spec.request,
                target_snapshot_id=spec.target_snapshot_id,
                slot=spec.slot,
                role=spec.role,
                label=spec.label,
                config_override=spec.config_override,
            )
        )

    @event_operation
    def map_ops(self, key, specs, *, max_concurrency=None):
        """Dispatch a wave of OpSpec calls and return CallResult rows in order."""
        return run_map_ops(self, key, specs, max_concurrency=max_concurrency)

    @event_operation
    def select_final_on_val(self, key, *, root, candidates, top_k=None, direction=None):
        """Evaluate missing validation scores and select the best candidate."""
        return run_select_final_on_val(
            self._kernel,
            self,
            key,
            root=root,
            candidates=candidates,
            top_k=top_k,
            direction=direction,
        )

    @event_operation
    def submit_evaluation(self, key, snapshot_id, split, attempt=None, task_ids=None, **options):
        """Queue a managed evaluation whose handle returns a CallResult."""
        return _submit_evaluation(self._kernel, key, snapshot_id, split, attempt, task_ids, **options)

    @event_operation
    def wait_any(self, handles):
        """Drive managed work and return the first finished handle in the given set."""
        return self._kernel.coordinator.wait_any(handles)

    def cancel(self, handle):
        """Request cancellation. Wait for the handle to observe its terminal state."""
        return self._kernel.coordinator.cancel(handle)


__all__ = [
    "CallResult",
    "OrchestrationRuntime",
    "ScopedRuntime",
    "_call_context",
    "_check_submission_key",
]
