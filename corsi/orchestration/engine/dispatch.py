# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Async coordinator submission, CallResult, and work-stream dispatch helpers."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from corsi.contracts.interfaces import InvalidInsightError, StatePermissionError
from corsi.contracts.validation import InvalidEvaluationResult, InvalidOperatorOutput
from corsi.kernel.dispatch.worker import ExecutionFailed
from corsi.orchestration.lifecycle import _check_search_split
from corsi.substrate.storage.snapshot_store import ScopeViolation

_BUSINESS_FAILURES = (
    ExecutionFailed,
    InvalidOperatorOutput,
    InvalidEvaluationResult,
    InvalidInsightError,
    ScopeViolation,
    StatePermissionError,
    TimeoutError,
)


@dataclass(frozen=True)
class CallResult:
    """Result envelope returned by asynchronous coordinator handles and map_ops."""

    key: str
    value: object = None
    error: Exception | None = None

    @property
    def failed(self):
        return self.error is not None


def _check_submission_key(key):
    if not isinstance(key, str) or not key or key.startswith("runtime:"):
        raise ValueError("Expected a nonempty logical submission key")


def _call_context(kernel, key):
    return dict(
        call_id=key,
        trace_id=hashlib.sha256(kernel.archive.run_id.encode()).hexdigest()[:32],
        span_id=hashlib.sha256(key.encode()).hexdigest()[:16],
    )


def _validate_work_request(runtime, request):
    kind = request.get("kind")
    if kind == "compute":
        required = {"key", "kind", "slot", "request"}
        allowed = required | {"role", "target_snapshot_id", "config_override", "parent_generation", "resource_request"}
        if not required <= request.keys() or not request.keys() <= allowed:
            raise ValueError("Compute work requests require key, slot, and request")
        slot = request["slot"]
        if not isinstance(slot, str) or slot not in runtime.resolve_operators():
            raise ValueError(f"Unknown compute operator slot: {slot!r}")
        if "resource_request" in request:
            from corsi.orchestration.engine.subprocess_common import _validate_resource_request

            _validate_resource_request(request["resource_request"])
        return request
    if kind == "edit":
        required = {"key", "kind", "parent_id", "task"}
        allowed = required | {"slot", "origin_parent_id", "scope_override", "config_override", "parent_generation"}
        if not required <= request.keys() or not request.keys() <= allowed:
            raise ValueError("Edit work requests require key, parent_id, and task")
        slot = request.get("slot", "optimize")
        if not isinstance(slot, str) or slot not in runtime.resolve_operators():
            raise ValueError(f"Unknown edit operator slot: {slot!r}")
        return request
    if kind == "rollout":
        required = {"key", "kind", "snapshot_id"}
        allowed = required | {"task_ids", "attempt", "parent_generation"}
        if not required <= request.keys() or not request.keys() <= allowed:
            raise ValueError("Rollout work requests require key and snapshot_id")
        return request
    if kind == "evaluate":
        if not {"snapshot_id", "split"} <= request.keys():
            raise ValueError("Evaluate work requests require snapshot_id and split")
        _check_search_split(request["split"])
        allowed = {
            "key",
            "kind",
            "snapshot_id",
            "split",
            "attempt",
            "task_ids",
            "deadline",
            "tasks_override",
            "parallelism",
            "dispatch_group",
            "parent_generation",
            "accept_completed_on_stop",
        }
        if not request.keys() <= allowed:
            raise ValueError("Evaluate work requests require public evaluation parameters")
        if "accept_completed_on_stop" in request and not isinstance(request["accept_completed_on_stop"], bool):
            raise ValueError("accept_completed_on_stop must be a boolean")
        return request
    raise ValueError(f"Unknown work stream request kind: {kind!r}")


def _is_work_started(kernel, managed_key, request):
    from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder
    from corsi.orchestration.engine.subprocess_common import _execution_id

    kind = request["kind"]
    if kind in ("evaluate", "rollout"):
        return bool(EvaluationRecorder(kernel.archive).load(managed_key))
    for journal_key in (
        managed_key,
        f"call:{managed_key}:identity",
        f"call:{managed_key}:terminal",
    ):
        if kernel.journal.get(journal_key) is not None:
            return True
    executor = getattr(kernel, "executor", None)
    if executor is not None and callable(getattr(executor, "recover", None)):
        return executor.recover(f"{_execution_id(kernel, kind, managed_key)}:0") is not None
    return False


def _submit_work_request(runtime, kernel, work_key, request, settle_cancelled):
    from corsi.contracts.evaluation import RolloutBatch
    from corsi.orchestration.engine.compute import run_compute_steps
    from corsi.orchestration.engine.edit import run_edit_steps
    from corsi.orchestration.engine.rollout_retain import _check_train_task_ids

    kind = request["kind"]
    if kind == "compute":
        canonical_slot = request["slot"]
        operator = runtime.resolve_operators()[canonical_slot]
        exec_slot = runtime.resolve_exec_slot(canonical_slot)

        def compute_steps():
            try:
                value = yield from run_compute_steps(
                    kernel,
                    work_key,
                    operator,
                    request=request["request"],
                    target_snapshot_id=request.get("target_snapshot_id"),
                    slot=exec_slot,
                    role=request.get("role"),
                    config_override=request.get("config_override"),
                    resource_request=request.get("resource_request"),
                )
            except _BUSINESS_FAILURES as exc:
                return CallResult(work_key, error=exc)
            return CallResult(work_key, value=value)

        return kernel.coordinator.submit(
            work_key,
            compute_steps,
            context=_call_context(kernel, work_key),
            settle_cancelled=settle_cancelled,
        )
    if kind == "edit":
        canonical_slot = request.get("slot", "optimize")
        editor = runtime.resolve_operators()[canonical_slot]
        exec_slot = runtime.resolve_exec_slot(canonical_slot)

        def edit_steps():
            try:
                value = yield from run_edit_steps(
                    kernel,
                    work_key,
                    request["parent_id"],
                    editor,
                    request=request["task"],
                    origin_parent_id=request.get("origin_parent_id"),
                    scope_override=request.get("scope_override"),
                    slot=exec_slot,
                    config_override=request.get("config_override"),
                )
            except _BUSINESS_FAILURES as exc:
                return CallResult(work_key, error=exc)
            return CallResult(work_key, value=value)

        return kernel.coordinator.submit(
            work_key,
            edit_steps,
            context=_call_context(kernel, work_key),
            settle_cancelled=settle_cancelled,
        )
    if kind == "rollout":
        snap_id = request["snapshot_id"]
        task_ids = _check_train_task_ids(kernel, request.get("task_ids"))
        attempt = request.get("attempt")

        def rollout_steps():
            try:
                report = yield from kernel.submitted_evaluation_steps(
                    work_key,
                    snap_id,
                    "train",
                    attempt,
                    list(task_ids) if task_ids is not None else None,
                    raise_on_stop=True,
                )
                primary_metric = kernel.config.get("primary_metric") or "score"
                cond = report.get("conditions") or {}
                if cond.get("primary_metric"):
                    primary_metric = str(cond["primary_metric"])
                snap_metrics = {str(k): float(v) for k, v in (report.get("metrics") or {}).items()}
                task_scores = {}
                for item in report.get("items") or ():
                    tid = item.get("task_id")
                    scores = item.get("scores") or {}
                    if tid and scores:
                        val = scores.get(primary_metric) if primary_metric in scores else next(iter(scores.values()))
                        if val is not None:
                            task_scores[str(tid)] = float(val)
                try:
                    kernel.run_state.record(snap_id)
                except KeyError:
                    kernel.run_state.register_root(snap_id)
                kernel.run_state.attach_rollout_scores(
                    str(report.get("evaluation_id", work_key)),
                    snap_id,
                    train_metrics=snap_metrics,
                    train_task_scores=task_scores,
                    failed=not bool(report.get("complete", True)),
                )
                batch = RolloutBatch(
                    key=work_key,
                    snapshot_ids=(snap_id,),
                    evaluation_id=str(report.get("evaluation_id", work_key)),
                    items=tuple(dict(item) for item in (report.get("items") or ())),
                    metrics=snap_metrics,
                    per_task_scores=task_scores,
                    primary_metric=primary_metric,
                    report=report,
                )
            except _BUSINESS_FAILURES as exc:
                return CallResult(work_key, error=exc)
            return CallResult(work_key, value=batch)

        return kernel.coordinator.submit(
            work_key,
            rollout_steps,
            context=_call_context(kernel, work_key),
            settle_cancelled=settle_cancelled,
        )
    options = {k: v for k, v in request.items() if k not in {"kind", "key", "parent_generation"}}
    return _submit_evaluation(kernel, work_key, settle_cancelled=settle_cancelled, **options)


def _submit_evaluation(
    kernel, key, snapshot_id, split, attempt=None, task_ids=None, *, settle_cancelled=False, **options
):
    _check_search_split(split)
    _check_submission_key(key)

    def steps():
        try:
            report = yield from kernel.submitted_evaluation_steps(key, snapshot_id, split, attempt, task_ids, **options)
        except _BUSINESS_FAILURES as exc:
            return CallResult(key, error=exc)
        return CallResult(key, value=report)

    return kernel.coordinator.submit(key, steps, context=_call_context(kernel, key), settle_cancelled=settle_cancelled)
