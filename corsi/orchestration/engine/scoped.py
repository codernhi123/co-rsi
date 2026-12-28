# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ScopedRuntime view for stage-isolated composite orchestration."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import replace
from types import MappingProxyType
from typing import TYPE_CHECKING

from corsi.contracts.models import Decision, ScopeSpec
from corsi.orchestration.capabilities import infer_role
from corsi.orchestration.engine.batch import _is_edit_op_spec, run_map_ops
from corsi.orchestration.engine.compute import run_compute_steps
from corsi.orchestration.engine.dispatch import (
    _is_work_started,
    _submit_evaluation,
    _submit_work_request,
    _validate_work_request,
)
from corsi.orchestration.engine.edit import run_edit_steps
from corsi.orchestration.engine.subprocess_common import _validate_resource_request
from corsi.substrate.storage.run_events import event_operation
from corsi.substrate.storage.scope_guard import ScopeGuard

if TYPE_CHECKING:
    from corsi.orchestration.runtime import OrchestrationRuntime


class ScopedRuntime:
    """Stage-isolated runtime view with narrowed Scope, mapped operators and namespaced keys."""

    def __init__(
        self,
        base_runtime: OrchestrationRuntime,
        *,
        stage_id: str,
        cycle_index: int,
        phase: str,
        base_attempt: int,
        stage_max_attempts: int,
        global_remaining_attempts: int | None = None,
        early_stop_stall: int | None = None,
        role_map: dict[str, str] | None = None,
        scope_spec=None,
        initial_run_root: str | None = None,
        coevolution_handoff: dict | None = None,
        step_index: int | None = None,
    ):
        self._base = base_runtime
        self._kernel = base_runtime.kernel
        self.stage_id = stage_id
        self.cycle_index = cycle_index
        self.phase = phase
        self._base_attempt = base_attempt
        self._stage_max_attempts = stage_max_attempts
        self._global_remaining = global_remaining_attempts
        self._early_stop_stall = early_stop_stall
        self._initial_run_root = initial_run_root
        self._coevolution_handoff = dict(coevolution_handoff) if coevolution_handoff else None
        self.step_index = step_index
        self._prefix = (
            f"s{step_index}:c{cycle_index}:{stage_id}" if step_index is not None else f"c{cycle_index}:{stage_id}"
        )
        self._attempt_tag = f"-c{cycle_index}-{stage_id}"
        self._role_map = dict(role_map or {})
        parent_guardrails = tuple(getattr(self._kernel.scope, "guardrail_globs", ()) or ())
        if isinstance(scope_spec, Mapping):
            raw_scope = dict(scope_spec)
            stage_guardrails = tuple(raw_scope.pop("guardrail_globs", ()) or ())
            self._scope_spec = ScopeSpec(**raw_scope)
        else:
            stage_guardrails = tuple(getattr(scope_spec, "guardrail_globs", ()) or ()) if scope_spec is not None else ()
            self._scope_spec = scope_spec
        effective_guardrails = tuple(dict.fromkeys((*parent_guardrails, *stage_guardrails)))
        self._scope_guard = (
            ScopeGuard(self._scope_spec, guardrail_globs=effective_guardrails)
            if self._scope_spec is not None
            else self._kernel.scope
        )
        mapped_ops = {}
        raw_ops = self._kernel.operators
        for slot in dict.fromkeys((*tuple(k for k in raw_ops if not k.startswith("stage.")), *self._role_map.keys())):
            target_key = self._role_map.get(slot, slot)
            spec = raw_ops.get(target_key, raw_ops.get(slot))
            if spec is not None:
                mapped_ops[slot] = spec
        self.operators = MappingProxyType(mapped_ops)

        self._counter_lock = threading.Lock()
        self._observed_attempts: set[str] = set()
        self._observed_retains: set[str] = set()
        self._retain_counted_step = False
        self.executed_attempts = 0
        self.promoted_count = 0
        self.stall_rounds = 0
        self.filter_reject_count = 0
        self.gate_reject_count = 0
        self.qualified_attempts: list[str] = []
        self.last_diagnosis = None
        self.last_rollout_report = None

    @property
    def max_attempts(self) -> int:
        if self._global_remaining is None:
            return self._stage_max_attempts
        return min(self._stage_max_attempts, max(0, self._global_remaining))

    @property
    def run_seed(self) -> int:
        return int(self.config.get("run_seed", 0))

    @property
    def scope_spec(self):
        """Return the narrowed ScopeSpec active for this stage."""
        return self._scope_spec if self._scope_spec is not None else self._base.scope_spec

    def rounds(self, method, start=0, *, divisor=1, limit="run"):
        # Each sub-orchestrator owns its local iteration budget.
        ceiling = self.max_attempts // divisor
        if isinstance(limit, int):
            ceiling = min(ceiling, limit)
        yield from range(start, ceiling)

    def _qualify_attempt(self, attempt: str) -> str:
        if not isinstance(attempt, str) or not attempt.startswith("attempt-"):
            return attempt
        if attempt.endswith(self._attempt_tag):
            return attempt
        parts = attempt.split("-", 2)
        local_idx = int(parts[1])
        suffix = f"-{parts[2]}" if len(parts) > 2 else ""
        return f"attempt-{self._base_attempt + local_idx}{suffix}{self._attempt_tag}"

    def _qualify_key(self, key: str) -> str:
        if key.startswith("attempt-") and ":" in key:
            att, rest = key.split(":", 1)
            return f"{self._qualify_attempt(att)}:{rest}"
        if key.startswith(f"{self._prefix}:"):
            return key
        return f"{self._prefix}:{key}"

    def _resolve_scope_override(self, base_snapshot, scope_override):
        if scope_override is not None and self._scope_spec is not None:
            from corsi.orchestration.engine.edit import _validate_scope_override

            base_snap = self._kernel.snapshots.load(base_snapshot)
            return _validate_scope_override(self._scope_guard, scope_override, base_snap).spec
        return scope_override if scope_override is not None else self._scope_spec

    def _phase_config(self, config_override):
        merged = {
            "composite_phase": self.phase,
            "composite_stage": self.stage_id,
            "composite_cycle": self.cycle_index,
        }
        if config_override:
            merged.update(config_override)
        return merged

    def _phase_request(self, request):
        from dataclasses import is_dataclass

        can_inject = (
            self._coevolution_handoff
            and is_dataclass(request)
            and hasattr(request, "coevolution_handoff")
        )
        if can_inject and getattr(request, "coevolution_handoff", None) is None:
            return replace(request, coevolution_handoff=dict(self._coevolution_handoff))
        return request

    def observe_step(self, *, retained: bool) -> None:
        """Record one completed orthogonal orchestrator step for stage caps and stall detection."""
        with self._counter_lock:
            self.executed_attempts += 1
            already_counted = self._retain_counted_step
            self._retain_counted_step = False
            if retained:
                if not already_counted:
                    self.promoted_count += 1
                self.stall_rounds = 0
            else:
                self.stall_rounds += 1

    def _observe_terminal(self, qualified_attempt: str, status: str) -> None:
        with self._counter_lock:
            if qualified_attempt in self._observed_attempts:
                return
            self._observed_attempts.add(qualified_attempt)
            self.qualified_attempts.append(qualified_attempt)
            self.executed_attempts += 1
            if status in ("promoted", "admitted", "updated"):
                self.promoted_count += 1
                self.stall_rounds = 0
            else:
                self.stall_rounds += 1
                if status == "rejected_filter":
                    self.filter_reject_count += 1
                elif status == "rejected_gate":
                    self.gate_reject_count += 1

    def _prior_validation(self, key, snapshot_id):
        """Reuse only the run baseline or the child evidence of a committed promotion."""
        from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder

        reference_key = f"{key}-reference"
        saved = self._base.load_record(reference_key)
        baseline = self._base.evaluation_report("baseline")
        if saved is not None:
            report = self._base.evaluation_report(saved["evaluation_id"])
        else:
            # Resume an older independent evaluation, even if only its plan was written.
            if EvaluationRecorder(self._kernel.archive).load(key):
                return None
            report = self._promotion_report(snapshot_id, baseline)
        if report is None:
            return None
        if (report["snapshot_id"], report["split"], report["complete"], report["conditions"]) != (
            snapshot_id,
            "val",
            True,
            baseline["conditions"],
        ):
            if saved is not None:
                raise ValueError("Evaluation identity conflicts with its persisted reference")
            return None
        self._base.record(reference_key, dict(evaluation_id=report["evaluation_id"]))
        return report

    def _promotion_report(self, snapshot_id, baseline):
        if snapshot_id == baseline["snapshot_id"]:
            return baseline
        snapshot = self._kernel.snapshot_reference(snapshot_id)
        promotions = self._kernel.archive.query(
            kind="attempt_finished",
            status="promoted",
            snapshot=snapshot,
        )
        for row in promotions:
            event = row["event"]
            refs = event.get("evaluation_refs", ())
            if event.get("candidate") == snapshot and len(refs) == 2:
                return self._base.evaluation_report(refs[1]["evaluation_id"])
        return None

    def _evaluation_key(self, key, snapshot_id):
        if key == "baseline" and self._initial_run_root is not None and snapshot_id == self._initial_run_root:
            return key
        return self._qualify_key(key)

    def evaluate(self, key, snapshot_id, split, attempt=None, task_ids=None, **options):
        q_att = self._qualify_attempt(attempt) if isinstance(attempt, str) else attempt
        if key == "baseline" and self._initial_run_root is not None and snapshot_id == self._initial_run_root:
            return self._base.evaluate("baseline", snapshot_id, split, attempt=q_att, task_ids=task_ids, **options)
        qualified = self._qualify_key(key)
        if key == "baseline" and (split, attempt, task_ids, options) == ("val", None, None, {}):
            report = self._prior_validation(qualified, snapshot_id)
            if report is not None:
                return report
        elif key == "baseline" and self._base.load_record(f"{qualified}-reference") is not None:
            raise ValueError("Evaluation identity conflicts with its persisted reference")
        return self._base.evaluate(qualified, snapshot_id, split, attempt=q_att, task_ids=task_ids, **options)

    def run_sandbox_hook(self, key, snapshot_id, entrypoint, payload, *, function_name="run", timeout=10.0):
        return self._base.run_sandbox_hook(
            self._qualify_key(key),
            snapshot_id,
            entrypoint,
            payload,
            function_name=function_name,
            timeout=timeout,
        )

    def evaluate_ensemble(
        self,
        evaluation_id,
        aggregator_snapshot_id,
        member_eval_ids,
        split,
        *,
        attempt=None,
        task_ids=None,
        entrypoint="ensemble.py",
        function_name="ensemble",
        timeout=10.0,
    ):
        from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder

        resolved_members = tuple(
            member_id if EvaluationRecorder(self._kernel.archive).load(member_id) else self._qualify_key(member_id)
            for member_id in member_eval_ids
        )
        qualified_attempt = self._qualify_attempt(attempt) if isinstance(attempt, str) else attempt
        return self._base.evaluate_ensemble(
            self._evaluation_key(evaluation_id, aggregator_snapshot_id),
            aggregator_snapshot_id,
            resolved_members,
            split,
            attempt=qualified_attempt,
            task_ids=task_ids,
            entrypoint=entrypoint,
            function_name=function_name,
            timeout=timeout,
        )

    def submit_evaluation(self, key, snapshot_id, split, attempt=None, task_ids=None, **options):
        return self._submit_evaluation(key, snapshot_id, split, attempt, task_ids, **options)

    def _submit_evaluation(self, key, snapshot_id, split, attempt=None, task_ids=None, **options):
        return _submit_evaluation(
            self._kernel,
            self._evaluation_key(key, snapshot_id),
            snapshot_id,
            split,
            attempt=self._qualify_attempt(attempt),
            task_ids=task_ids,
            **options,
        )

    @event_operation
    def work_stream(self, name, initial=(), *, window_size=None, max_staleness=None):
        """Open or recover a stage-namespaced business-stateless WorkStream."""
        from corsi.kernel.scheduling.stream import WorkStream

        def _submit(work_key, request, settle):
            q_key = self._qualify_key(work_key)
            q_req = dict(request)
            if isinstance(q_req.get("attempt"), str):
                q_req["attempt"] = self._qualify_attempt(q_req["attempt"])
            q_req["config_override"] = self._phase_config(q_req.get("config_override"))
            if "request" in q_req:
                q_req["request"] = self._phase_request(q_req["request"])
            if "task" in q_req:
                q_req["task"] = self._phase_request(q_req["task"])
            if q_req.get("kind") == "edit":
                if "origin_parent_id" not in q_req:
                    q_req["origin_parent_id"] = q_req.get("parent_id")
                q_req["scope_override"] = self._resolve_scope_override(q_req["parent_id"], q_req.get("scope_override"))
            return _submit_work_request(self, self._kernel, q_key, q_req, settle)

        return WorkStream(
            name,
            initial,
            kernel=self._kernel,
            open_streams=self._base.open_streams,
            submit_work=_submit,
            is_started=lambda managed_key, request: _is_work_started(self._kernel, managed_key, request),
            validate_request=lambda request: _validate_work_request(self, request),
            qualify_key=self._qualify_key,
            window_size=window_size,
            max_staleness=max_staleness,
        )

    def resolve_operators(self):
        """Instantiate stage-scoped operators using role_map with root fallback."""
        from corsi.kernel.evaluation.managed import construct

        resolved = {}
        for slot, spec in self.operators.items():
            if isinstance(spec, list):
                resolved[slot] = [construct(item) for item in spec]
            else:
                resolved[slot] = construct(spec)
        return resolved

    def resolve_exec_slot(self, slot: str) -> str:
        """Return the stage-mapped execution slot name for a canonical slot."""
        return self._role_map.get(slot, slot)

    def operator_spec(self, slot: str):
        """Return the configured operator binding spec for a stage slot with root fallback."""
        mapped = self._role_map.get(slot, slot)
        spec = self._base.operator_spec(mapped)
        return spec if spec is not None else self._base.operator_spec(slot)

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
        """Run a stage-namespaced ReadOperator while preserving semantic role permissions."""
        q_key = self._qualify_key(key)
        mapped_slot = self._role_map.get(slot, slot) if slot else None
        eff_role = infer_role(operator, role=role, slot=slot)
        result = self._base.compute(
            q_key,
            operator,
            request=self._phase_request(request),
            target_snapshot_id=target_snapshot_id,
            slot=mapped_slot,
            role=eff_role,
            label=label,
            config_override=self._phase_config(config_override),
            resource_request=resource_request,
        )
        with self._counter_lock:
            if eff_role == "diagnose":
                self.last_diagnosis = result
            elif eff_role == "filter" and isinstance(result, Decision) and not result.accepted:
                self.filter_reject_count += 1
            elif eff_role == "gate" and isinstance(result, Decision) and not result.accepted:
                self.gate_reject_count += 1
        return result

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
        """Queue a stage-namespaced ReadOperator call preserving semantic role permissions."""
        _validate_resource_request(resource_request)
        q_key = self._qualify_key(key)
        mapped_slot = self._role_map.get(slot, slot) if slot else None
        eff_role = infer_role(operator, role=role, slot=slot)
        return self._base.submit_compute(
            q_key,
            operator,
            request=self._phase_request(request),
            target_snapshot_id=target_snapshot_id,
            slot=mapped_slot,
            role=eff_role,
            label=label,
            config_override=self._phase_config(config_override),
            resource_request=resource_request,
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
        """Run a stage-scoped EditOperator enforcing narrowed ScopeSpec (Invariant I-1)."""
        return self._base.edit(
            self._qualify_key(key),
            base_snapshot,
            editor,
            request=self._phase_request(request),
            origin_parent_id=origin_parent_id,
            scope_override=self._resolve_scope_override(base_snapshot, scope_override),
            slot=self._role_map.get(slot, slot),
            label=label,
            config_override=self._phase_config(config_override),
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
        """Queue a stage-scoped EditOperator call enforcing narrowed ScopeSpec."""
        return self._base.submit_edit(
            self._qualify_key(key),
            base_snapshot,
            editor,
            request=self._phase_request(request),
            origin_parent_id=origin_parent_id,
            scope_override=self._resolve_scope_override(base_snapshot, scope_override),
            slot=self._role_map.get(slot, slot),
            label=label,
            config_override=self._phase_config(config_override),
            settle_cancelled=settle_cancelled,
        )

    @event_operation
    def rollout(self, key, snapshot_id, **kwargs):
        """Run a stage-namespaced Train rollout and capture last_rollout_report."""
        if kwargs.get("attempt") is not None:
            kwargs = dict(kwargs, attempt=self._qualify_attempt(kwargs["attempt"]))
        batch = self._base.rollout(self._qualify_key(key), snapshot_id, **kwargs)
        with self._counter_lock:
            self.last_rollout_report = batch.report
        return batch

    def _qualify_op_key(self, key: str) -> str:
        return self._qualify_key(key)

    def _op_spec_steps(self, spec):
        q_key = self._qualify_key(spec.key)
        cfg_override = self._phase_config(spec.config_override)
        phased_request = self._phase_request(spec.request)
        if _is_edit_op_spec(spec):
            slot = spec.slot or "optimize"
            mapped_slot = self._role_map.get(slot, slot)
            scope_override = self._resolve_scope_override(spec.base_snapshot_id, None)
            return (
                yield from run_edit_steps(
                    self._kernel,
                    q_key,
                    spec.base_snapshot_id,
                    spec.operator,
                    request=phased_request,
                    origin_parent_id=spec.origin_parent_id,
                    scope_override=scope_override,
                    slot=mapped_slot,
                    label=spec.label,
                    config_override=cfg_override,
                )
            )
        mapped_slot = self._role_map.get(spec.slot, spec.slot) if spec.slot else None
        eff_role = infer_role(spec.operator, role=spec.role, slot=spec.slot)
        result = yield from run_compute_steps(
            self._kernel,
            q_key,
            spec.operator,
            request=phased_request,
            target_snapshot_id=spec.target_snapshot_id,
            slot=mapped_slot,
            role=eff_role,
            label=spec.label,
            config_override=cfg_override,
        )
        with self._counter_lock:
            if eff_role == "diagnose":
                self.last_diagnosis = result
            elif eff_role == "filter" and isinstance(result, Decision) and not result.accepted:
                self.filter_reject_count += 1
            elif eff_role == "gate" and isinstance(result, Decision) and not result.accepted:
                self.gate_reject_count += 1
        return result

    @event_operation
    def retain(self, key, snapshot_id, *, parents, kind="promoted", evidence_ids=(), reason=""):
        """Promote a stage candidate in RunState and update stage promotion counters."""
        q_key = self._qualify_key(key)
        record = self._base.retain(
            q_key,
            snapshot_id,
            parents=parents,
            kind=kind,
            evidence_ids=evidence_ids,
            reason=reason,
        )
        with self._counter_lock:
            if q_key not in self._observed_retains:
                self._observed_retains.add(q_key)
                self.promoted_count += 1
                self.stall_rounds = 0
                self._retain_counted_step = True
        return record

    @event_operation
    def map_ops(self, key, specs, *, max_concurrency=None):
        """Dispatch a stage-namespaced wave of OpSpec calls through ScopedRuntime."""
        return run_map_ops(self, self._qualify_key(key), specs, max_concurrency=max_concurrency)

    @event_operation
    def select_final_on_val(self, key, *, root, candidates, top_k=None, direction=None):
        """Evaluate missing Val scores and select best candidate under stage namespace."""
        return self._base.select_final_on_val(
            self._qualify_key(key),
            root=root,
            candidates=candidates,
            top_k=top_k,
            direction=direction,
        )

    def terminal(self, attempt):
        q_att = self._qualify_attempt(attempt)
        event = self._base.terminal(q_att)
        if event is not None:
            self._observe_terminal(q_att, event["status"])
        return event

    def started(self, attempt):
        return self._base.started(self._qualify_attempt(attempt))

    def start(self, attempt, *, parent=None):
        return self._base.start(self._qualify_attempt(attempt), parent=parent)

    def parent(self, attempt):
        return self._base.parent(self._qualify_attempt(attempt))

    def register_parent(self, attempt, parent):
        return self._base.register_parent(self._qualify_attempt(attempt), parent)

    def stop_reason(self):
        global_stop = self._base.stop_reason()
        if global_stop:
            return global_stop
        if self._early_stop_stall is not None and self.stall_rounds >= self._early_stop_stall:
            return "stage_stall"
        return None

    def context(self, attempt):
        return self._base.context(self._qualify_attempt(attempt))

    def selection_versions(self, attempt, ids):
        return self._base.selection_versions(self._qualify_attempt(attempt), ids)

    def rollout_input(self, attempt, parent, ctx, *, key=None):
        q_key = self._qualify_key(key) if key is not None else None
        return self._base.rollout_input(self._qualify_attempt(attempt), parent, ctx, key=q_key)

    def record_candidate(
        self,
        attempt,
        parent,
        mutation,
        report,
        *,
        additional_sources=(),
        reference_evaluations=(),
    ):
        return self._base.record_candidate(
            self._qualify_attempt(attempt),
            parent,
            mutation,
            report,
            additional_sources=(self._qualify_attempt(source) for source in additional_sources),
            reference_evaluations=(self._qualify_key(key) for key in reference_evaluations),
        )

    def gate_reports(self, attempt, parent, candidate, **kwargs):
        qualified = self._qualify_attempt(attempt)
        if kwargs.get("parent_report") is None:
            kwargs["parent_report"] = self._prior_validation(f"{qualified}:parent-val", parent)
        return self._base.gate_reports(qualified, parent, candidate, **kwargs)

    def conclude_gate(self, attempt, parent, candidate, decision, reports, *, accept, admission=False):
        q_att = self._qualify_attempt(attempt)
        res = self._base.conclude_gate(q_att, parent, candidate, decision, reports, accept=accept, admission=admission)
        self._observe_terminal(q_att, ("admitted" if admission else "promoted") if accept else "rejected_gate")
        return res

    def finish_attempt(self, attempt, status, reason, **fields):
        q_att = self._qualify_attempt(attempt)
        res = self._base.finish_attempt(q_att, status, reason, **fields)
        self._observe_terminal(q_att, status)
        return res

    def retain_update(self, attempt, parent, candidate, reason, *, reports=(), decision=None):
        q_att = self._qualify_attempt(attempt)
        res = self._base.retain_update(q_att, parent, candidate, reason, reports=reports, decision=decision)
        self._observe_terminal(q_att, "updated")
        return res

    def fail(self, attempt, reason, *, stage=None):
        q_att = self._qualify_attempt(attempt)
        if stage is None:
            self._base.fail(q_att, reason)
        else:
            self._base.fail(q_att, reason, stage=stage)
        self._observe_terminal(q_att, "failed")

    def load_state(self, key):
        return self._base.load_state(f"{self._prefix}:{key}")

    def save_state(self, *, key, value):
        return self._base.save_state(key=f"{self._prefix}:{key}", value=value)

    def record(self, key, value):
        return self._base.record(self._qualify_key(key), value)

    def load_record(self, key):
        return self._base.load_record(self._qualify_key(key))

    def result(self, key):
        return self._base.result(self._qualify_key(key))

    def artifact(self, call_key, name, **options):
        return self._base.artifact(self._qualify_key(call_key), name, **options)

    def checkpoint_artifact(self, call_key, name, **options):
        return self._base.checkpoint_artifact(self._qualify_key(call_key), name, **options)

    def file_access(self, path):
        return self._scope_guard.resolve(path)

    def rng(self, step_key):
        return self._base.rng(self._qualify_key(step_key))

    def record_result(self, attempt, stage, result):
        return self._base.record_result(self._qualify_attempt(attempt), stage, result)

    def inherit(self, attempt, source, stages):
        return self._base.inherit(self._qualify_attempt(attempt), self._qualify_attempt(source), stages)

    def record_train_candidate(self, attempt, parent, candidate, report, baseline):
        return self._base.record_train_candidate(
            self._qualify_attempt(attempt), parent, candidate, report, baseline
        )

    def evaluation_report(self, key):
        if key == "baseline":
            return self._base.evaluation_report("baseline")
        q_key = self._qualify_key(key)
        try:
            return self._base.evaluation_report(q_key)
        except (KeyError, ValueError):
            return self._base.evaluation_report(key)

    def evaluate_many(self, requests, *, parallelism):
        qualified = []
        for req in requests:
            item = dict(req)
            if "evaluation_id" in item:
                item["evaluation_id"] = self._qualify_key(item["evaluation_id"])
            if item.get("attempt") is not None:
                item["attempt"] = self._qualify_attempt(item["attempt"])
            qualified.append(item)
        return self._base.evaluate_many(qualified, parallelism=parallelism)

    def conclude_group_gate(self, attempt, parent, candidate, decision, reports, *, accept, group_tasks):
        q_att = self._qualify_attempt(attempt)
        res = self._base.conclude_group_gate(
            q_att, parent, candidate, decision, reports, accept=accept, group_tasks=group_tasks
        )
        self._observe_terminal(q_att, "promoted" if accept else "rejected_gate")
        return res

    def commit_evolution_round(self, round_id, entries, *, attempts, selected):
        q_attempts = [self._qualify_attempt(att) for att in attempts]
        q_entries = [dict(row, attempt=self._qualify_attempt(row["attempt"])) for row in entries]
        return self._base.commit_evolution_round(
            f"{self._prefix}:{round_id}",
            q_entries,
            attempts=q_attempts,
            selected=selected,
        )

    @staticmethod
    def commit_round(method, index, state, snapshots, *, baseline="baseline"):
        return None

    @staticmethod
    def import_round(method, *, rescore=None):
        return 0, None

    def view(self, snapshot_id):
        return self._kernel.snapshots.view(self._base.snapshot(snapshot_id), self._scope_guard)

    def select_handoff_version(self, versions: list[str]) -> str:
        if not versions:
            raise ValueError("Stage versions cannot be empty")
        if self.config["primary_metric"] is not None:
            report = self._base.evaluation_report("baseline")
            direction = report["conditions"]["metrics"][self.config["primary_metric"]]["direction"]
            sign = -1 if direction == "maximize" else 1
            scored = [v for v in self._base.versions(versions) if v.val_score is not None]
            if scored:
                return min(
                    scored,
                    key=lambda v: (sign * v.val_score, -v.accepted_order, v.snapshot_id),
                ).snapshot_id
        return versions[-1]

    def finish(self, reason, versions):
        selected = self.select_handoff_version(versions) if versions else None
        return self.finish_selected(reason, versions, selected)

    def finish_selected(self, reason, versions, selected, *, selected_evaluation=None, **fields):
        if "selected_search" in fields:
            raise ValueError("Search selection requires a top-level Orchestrator")
        if selected_evaluation is not None:
            if selected not in versions:
                raise ValueError("Final selection must belong to the output versions")
            from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder

            resolved_eval = (
                selected_evaluation
                if EvaluationRecorder(self._kernel.archive).load(selected_evaluation)
                else self._evaluation_key(selected_evaluation, selected)
            )
            fields["selected_evaluation"] = _selection_evidence(
                self._base, self._kernel, selected, resolved_eval
            )
        return dict(
            status="stage_finished",
            reason=reason,
            versions=list(versions),
            selected_version=selected,
            stage_id=self.stage_id,
            cycle=self.cycle_index,
            phase=self.phase,
            executed_attempts=self.executed_attempts,
            promoted_count=self.promoted_count,
            stall_rounds=self.stall_rounds,
            filter_reject_count=self.filter_reject_count,
            gate_reject_count=self.gate_reject_count,
            qualified_attempts=list(self.qualified_attempts),
            **fields,
        )

    @staticmethod
    def commit_candidate_decision(*args, **kwargs):
        raise ValueError("Candidate decisions require a top-level Orchestrator")

    @staticmethod
    def finish_candidate_search(*args, **kwargs):
        raise ValueError("Candidate search requires a top-level Orchestrator")

    def __getattr__(self, name):
        return getattr(self._base, name)


def _selection_evidence(runtime, kernel, selected, evaluation_id):
    from corsi.orchestration.lifecycle import _selection_evidence as _select_ev

    return _select_ev(runtime, kernel, selected, evaluation_id)
