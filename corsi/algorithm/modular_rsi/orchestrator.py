# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ModularRSI orchestrator for CO-RSI.

Paper:
    ModularRSI: Modular and Generalizable Recursive Harness Self-Improvement
    (Siwei Wu, Jincheng Ren, Yizhi Li, ..., Chenghua Lin, 2026, arXiv:2609.14857v1)

Reference repository:
    URL: https://github.com/IQuestLab/ModularRSI
    Commit: ed1e545bc60f050b404474e51ee18021777a0e23
    Core reference files:
        - ``src/harbor/agents/terminus_2_modular/self_evo/online_evo.py``
        - ``src/harbor/agents/terminus_2_modular/self_evo/router.py``
        - ``src/harbor/agents/terminus_2_modular/self_evo/routing.py``
        - ``src/harbor/agents/terminus_2_modular/self_evo/clustering.py``
        - ``src/harbor/agents/terminus_2_modular/self_evo/portfolio.py``
        - ``src/harbor/agents/terminus_2_modular/self_evo/two_lane.py``
        - ``src/harbor/agents/terminus_2_modular/self_evo/promotion.py``
        - ``src/harbor/agents/terminus_2_modular/self_evo/rebase.py``
        - ``src/harbor/agents/terminus_2_modular/self_evo/confirm.py``
"""

from __future__ import annotations

import base64
import contextlib
import difflib
import json
import math
import random
from typing import Any

from corsi.algorithm.modular_rsi import prompt_templates
from corsi.algorithm.modular_rsi.config import normalize_config, prepare, validate_loop
from corsi.algorithm.modular_rsi.state import (
    LANE_INCUMBENT,
    LANE_OUT_OF_SCOPE,
    PARSE_FAILED,
    STATE_ATTEMPTED,
    STATE_PROMOTED,
    STATE_REJECTED_IMPLEMENTATION,
    STATE_REJECTED_PROPOSAL,
    STATE_SELECTED,
    STATE_SUPERSEDED,
    STATE_TABOO,
    DiagnosisTask,
    EvolutionHistory,
    FindingRecord,
    ProposalBacklog,
    ProposalRecord,
    ReviewHealth,
    RolloutObservation,
    RouterLedger,
    RoutingDecision,
    TrajectoryMemory,
    check_action_gate,
    compute_disjoint_rebase,
    evaluate_paired_regression,
    extract_observations_from_report,
    is_execution_code_break,
    is_passing,
    make_finding_id,
    plan_lane_promotion_order,
    route_batch,
    run_program_check,
)
from corsi.contracts.models import DiagnoseInput, DiagnosisReport, FilterInput, ScopeSpec
from corsi.contracts.validation import InvalidEvaluationResult
from corsi.kernel.batching import FAILURES
from corsi.kernel.dispatch.worker import encode
from corsi.orchestration.context import runtime_seed
from corsi.orchestration.runtime import CallResult
from corsi.substrate.metering.llm_meter import BudgetExhausted
from corsi.substrate.storage.scope_guard import ScopeGuard, narrow_scope_spec

__all__ = ["ModularRSIOrchestrator", "Orchestrator", "normalize_config", "prepare", "validate_loop"]
configurable_operators = ("diagnose", "optimize", "filter")
ALLOW_EXTENDED_READONLY_ROLES = True
RETIRES_ORCHESTRATOR_SEED = True


def _start_control(runtime, attempt: str, *, parent: str) -> None:
    try:
        runtime.start(attempt, parent=parent, control=True)
    except TypeError:
        runtime.start(attempt, parent=parent)


def _primary_score(report: dict[str, Any], metric: str) -> float:
    raw = (report.get("metrics") or {}).get(metric)
    if isinstance(raw, dict):
        for key in ("mean", "value", "score"):
            if isinstance(raw.get(key), (int, float)):
                return float(raw.get(key))
    return float(raw)


def _metric_info(runtime, sample_report: dict[str, Any]) -> tuple[str, str]:
    metric = runtime.config.get("primary_metric")
    if metric is None:
        metrics_map = (sample_report.get("conditions") or {}).get("metrics") or {}
        metric = next(iter(sorted(metrics_map)), "score")
    meta = ((sample_report.get("conditions") or {}).get("metrics") or {}).get(metric) or {}
    direction = str(meta.get("direction") or "maximize")
    return str(metric), direction


def _is_better_score(candidate: float, incumbent: float, direction: str) -> bool:
    if direction == "minimize":
        return candidate < incumbent
    return candidate > incumbent


def _snapshot_files(runtime, snapshot_id: str) -> dict[str, bytes]:
    return dict(runtime.view(snapshot_id).files)


def _build_unified_diff(
    before_files: dict[str, bytes],
    after_files: dict[str, bytes],
    *,
    max_chars: int = 8000,
) -> tuple[str, list[str]]:
    changed_paths: list[str] = []
    chunks: list[str] = []
    for path in sorted(set(before_files) | set(after_files)):
        old_raw = before_files.get(path)
        new_raw = after_files.get(path)
        if old_raw == new_raw:
            continue
        changed_paths.append(path)
        old_text = old_raw.decode("utf-8", errors="replace") if old_raw is not None else ""
        new_text = new_raw.decode("utf-8", errors="replace") if new_raw is not None else ""
        diff_lines = list(
            difflib.unified_diff(
                old_text.splitlines(keepends=True),
                new_text.splitlines(keepends=True),
                fromfile=f"a/{path}",
                tofile=f"b/{path}",
            )
        )
        if diff_lines:
            chunks.append("".join(diff_lines))
    combined = "\n".join(chunks).strip()
    if not combined:
        return "(no textual diff)", changed_paths
    if len(combined) > max_chars:
        combined = combined[:max_chars] + "\n...[diff truncated]"
    return combined, changed_paths


def _mutation_from_edit(runtime, base_snapshot: str, cand_snap, receipt) -> tuple[dict[str, Any], Any]:
    cand_id = cand_snap.snapshot_id
    if cand_id == base_snapshot and not getattr(receipt, "tool_artifacts", ()):
        return {"snapshot_id": None, "diff": encode(())}, None
    diff_obj = runtime.state.diff(cand_id, against=base_snapshot)
    return {"snapshot_id": cand_id, "diff": encode(diff_obj.files)}, diff_obj


def _resolve_module_scopes(
    runtime,
    config: dict[str, Any],
    root: str,
) -> tuple[dict[str, list[str]], dict[str, ScopeSpec], dict[str, ScopeGuard]]:
    root_paths = sorted(runtime.view(root).files)
    raw_modules = config.get("modules") or {}
    if raw_modules:
        module_globs = {name: list(paths) for name, paths in raw_modules.items()}
    else:
        editable = list(runtime.scope_spec.editable_globs)
        module_globs = {"harness": editable}

    locked = config.get("locked_module")
    if locked is not None:
        if locked not in module_globs:
            raise ValueError(f"locked_module {locked!r} is not in declared modules {sorted(module_globs)}")
        module_globs = {locked: module_globs[locked]}

    scopes: dict[str, ScopeSpec] = {}
    guards: dict[str, ScopeGuard] = {}
    guardrail_globs = getattr(getattr(getattr(runtime, "_kernel", None), "scope", None), "guardrail_globs", None)
    for mod_name, globs in module_globs.items():
        mod_scope = narrow_scope_spec(
            runtime.scope_spec,
            {"editable": globs},
            snapshot_paths=root_paths,
        )
        scopes[mod_name] = mod_scope
        guards[mod_name] = (
            ScopeGuard(mod_scope, guardrail_globs=guardrail_globs)
            if guardrail_globs is not None
            else ScopeGuard(mod_scope)
        )
    return module_globs, scopes, guards


def _module_editable_paths(
    runtime,
    snapshot_id: str,
    scope_guard: ScopeGuard,
) -> list[str]:
    files = runtime.view(snapshot_id).files
    return sorted(path for path in files if scope_guard.resolve(path) == "editable")


def _finish_no_change(runtime, attempt: str, parent: str, reason: str) -> None:
    if runtime.terminal(attempt) is not None:
        return
    try:
        runtime.validation_report(parent)
    except InvalidEvaluationResult:
        runtime.finish_attempt(attempt, "rejected_filter", f"no_change: {reason}", parent=parent)
        return
    runtime.finish_attempt(attempt, "no_change", reason, parent=parent)


def _finish_failed(runtime, attempt: str, reason: str) -> None:
    if runtime.terminal(attempt) is None:
        runtime.fail(attempt, reason)


def _drain_handles(runtime, in_flight: dict[Any, Any]) -> None:
    """Cancel and drain outstanding managed handles so coordinator.require_idle() stays clean."""
    for handle in list(in_flight):
        cancel = getattr(handle, "cancel", None)
        if callable(cancel):
            cancel()
    pending = set(in_flight)
    while pending:
        try:
            finished = runtime.wait_any(pending)
        except Exception:
            break
        pending.discard(finished)
        with contextlib.suppress(Exception):
            finished.result()


def _run_parallel_calls(runtime, jobs: list[tuple[str, Any]], max_workers: int, submitter) -> dict[str, CallResult]:
    if not jobs:
        return {}
    limit = max(1, max_workers)
    if limit == 1 or len(jobs) == 1:
        results: dict[str, CallResult] = {}
        for job_id, payload in jobs:
            results[job_id] = submitter(job_id, payload, sync=True)
        return results

    queue = list(jobs)
    in_flight: dict[Any, str] = {}
    results = {}
    try:
        while queue or in_flight:
            while queue and len(in_flight) < limit:
                job_id, payload = queue.pop(0)
                handle = submitter(job_id, payload, sync=False)
                in_flight[handle] = job_id
            if not in_flight:
                break
            finished = runtime.wait_any(set(in_flight))
            job_id = in_flight.pop(finished)
            results[job_id] = finished.result()
    except BaseException:
        _drain_handles(runtime, in_flight)
        raise
    return results


def _run_parallel_evaluations(
    runtime,
    jobs: list[tuple[str, str, str, str, tuple[str, ...]]],
    max_workers: int,
) -> dict[str, dict[str, Any]]:
    """Run (job_id, eval_key, snapshot_id, attempt, task_ids) evaluations concurrently up to max_workers."""
    if not jobs:
        return {}
    limit = max(1, max_workers)

    def _run_sequential(
        pending_jobs: list[tuple[str, str, str, str, tuple[str, ...]]],
    ) -> dict[str, dict[str, Any]]:
        seq_out: dict[str, dict[str, Any]] = {}
        for job_id, eval_key, snap_id, attempt, task_ids in pending_jobs:
            seq_out[job_id] = runtime.evaluate(eval_key, snap_id, "train", attempt=attempt, task_ids=task_ids)
        return seq_out

    if limit == 1 or len(jobs) == 1 or not hasattr(runtime, "submit_evaluation"):
        return _run_sequential(jobs)

    queue = list(jobs)
    in_flight: dict[Any, tuple[str, str, str, str, tuple[str, ...]]] = {}
    out: dict[str, dict[str, Any]] = {}
    try:
        while queue or in_flight:
            while queue and len(in_flight) < limit:
                spec = queue.pop(0)
                _job_id, eval_key, snap_id, attempt, task_ids = spec
                handle = runtime.submit_evaluation(eval_key, snap_id, "train", attempt=attempt, task_ids=task_ids)
                in_flight[handle] = spec
            if not in_flight:
                break
            finished = runtime.wait_any(set(in_flight))
            spec = in_flight.pop(finished)
            res = finished.result()
            if isinstance(res, CallResult):
                if res.failed:
                    raise res.error
                out[spec[0]] = res.value
            else:
                out[spec[0]] = res
    except ValueError as exc:
        _drain_handles(runtime, in_flight)
        if "managed cooperative runner" not in str(exc):
            raise
        remaining = [spec for spec in jobs if spec[0] not in out]
        out.update(_run_sequential(remaining))
    except BaseException:
        _drain_handles(runtime, in_flight)
        raise
    return out


def _collect_k_rolls(
    runtime,
    *,
    key_prefix: str,
    snapshot_id: str,
    batch_ids: tuple[str, ...],
    k_rollouts: int,
    attempt: str,
    metric: str | None,
    direction: str | None,
    max_trace_chars: int,
) -> tuple[list[RolloutObservation], dict[str, Any], list[str], str, str]:
    """Run K independent Train rollouts for the batch and extract RolloutObservations."""
    eval_reps = int((runtime.config.get("evaluation_options") or {}).get("repetitions") or 1)
    n_eval_calls = max(1, math.ceil(k_rollouts / max(1, eval_reps)))
    all_obs: list[RolloutObservation] = []
    eval_ids: list[str] = []
    first_report: dict[str, Any] = {}
    resolved_metric = metric
    resolved_direction = direction

    for call_idx in range(n_eval_calls):
        eval_key = f"{key_prefix}:roll-{call_idx}"
        report = runtime.evaluate(eval_key, snapshot_id, "train", attempt=attempt, task_ids=batch_ids)
        if not first_report:
            first_report = report
        if resolved_metric is None or resolved_direction is None:
            resolved_metric, resolved_direction = _metric_info(runtime, report)
        eval_ids.append(report["evaluation_id"])
        batch_obs = extract_observations_from_report(
            report,
            metric=resolved_metric,
            direction=resolved_direction,
            roll_offset=call_idx * eval_reps,
            max_trace_chars=max_trace_chars,
        )
        all_obs.extend(batch_obs)

    by_task: dict[str, list[RolloutObservation]] = {}
    for obs in all_obs:
        bucket = by_task.setdefault(obs.task_id, [])
        if len(bucket) < k_rollouts:
            bucket.append(obs)
    trimmed = [obs for task_id in batch_ids for obs in by_task.get(task_id, ())]
    return trimmed, first_report, eval_ids, resolved_metric or "score", resolved_direction or "maximize"


def _format_proposal_brief(
    module: str,
    proposal: ProposalRecord,
    backlog: ProposalBacklog,
    history_text: str,
    *,
    editable_globs: list[str] | tuple[str, ...] = (),
    repair_brief: str = "",
) -> str:
    finding_blocks: list[str] = []
    for fid in proposal.finding_ids:
        rec = backlog.findings.get(fid)
        if rec is None:
            continue
        body = json.dumps(rec.raw_finding, indent=2, ensure_ascii=False)[:3000]
        finding_blocks.append(f"### Finding `{fid}` (task={rec.task_id}, step={rec.step})\n```json\n{body}\n```")
    findings_text = "\n\n".join(finding_blocks) if finding_blocks else "(no findings attached)"
    repair_section = (
        prompt_templates.MODIFY_REPAIR_SECTION.format(repair_brief=repair_brief)
        if repair_brief
        else ""
    )
    globs_line = f"\n- Editable globs: {', '.join(editable_globs)}" if editable_globs else ""
    body_text = prompt_templates.MODIFY_PROPOSAL_TEMPLATE.format(
        module=module,
        proposal_id=proposal.proposal_id,
        lane=proposal.lane,
        action=proposal.action,
        target_file=proposal.target_file or "(new file/section within module)",
        behavioral_delta=proposal.behavioral_delta or "(unspecified)",
        causal_hypothesis=proposal.causal_hypothesis or "(unspecified)",
        action_guidance=prompt_templates.ACTION_GUIDANCE.get(proposal.action, ""),
        n_findings=len(finding_blocks),
        findings_block=findings_text,
        evolution_history=history_text,
        repair_section=repair_section,
    )
    return body_text + globs_line


def _decode_plan(report: DiagnosisReport) -> dict[str, Any]:
    raw = report.plan
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            return {}
    return {}


def _build_rebase_diagnosis(
    parent_id: str,
    writes: dict[str, bytes],
    deletes: list[str],
    summary: str,
) -> DiagnosisReport:
    encoded_writes = {
        path: base64.b64encode(content).decode("ascii")
        for path, content in sorted(writes.items())
    }
    return DiagnosisReport(
        parent_snapshot_id=parent_id,
        summary=summary,
        plan=json.dumps(
            {
                "mode": "rebase_merge",
                "writes": encoded_writes,
                "deletes": list(deletes),
            },
            ensure_ascii=False,
        ),
    )


def _record_task_rewards(
    store: dict[str, dict[str, list[float]]],
    snapshot_id: str,
    observations: list[RolloutObservation],
    *,
    pass_threshold: float,
    direction: str = "maximize",
) -> None:
    per_task = store.setdefault(snapshot_id, {})
    for obs in observations:
        if obs.reward is None:
            continue
        passed_val = 1.0 if is_passing(obs, pass_threshold, direction=direction) else 0.0
        per_task.setdefault(obs.task_id, []).append(passed_val)


class ModularRSIOrchestrator:
    """Contrastive, module-scoped, two-lane validation-gated harness evolution orchestrator."""

    @staticmethod
    def run(ctx):
        return _ModularRSIRunner(ctx).execute()


class _ModularRSIRunner:
    """Stateful execution driver isolated inside the orchestrator module."""

    def __init__(self, ctx) -> None:
        self.runtime = ctx.runtime
        self.config = normalize_config(dict(ctx.config))
        self.root = ctx.root
        self.train_ids = [task.task_id for task in self.runtime.tasks if task.split == "train"]
        self.val_ids = [task.task_id for task in self.runtime.tasks if task.split == "val"]
        self.module_globs, self.module_scopes, self.module_guards = _resolve_module_scopes(
            self.runtime,
            self.config,
            self.root,
        )
        self.full_guard = ScopeGuard(
            self.runtime.scope_spec,
            guardrail_globs=getattr(
                getattr(getattr(self.runtime, "_kernel", None), "scope", None),
                "guardrail_globs",
                (),
            ),
        )
        self.metric: str | None = None
        self.direction: str | None = None
        self.baseline_report: dict[str, Any] = {}
        self.state: dict[str, Any] = {}
        self.module_ledgers: dict[str, RouterLedger] = {}
        self.module_memories: dict[str, TrajectoryMemory] = {}
        self.module_review_health: dict[str, ReviewHealth] = {}
        self.backlog = ProposalBacklog()
        self.evo_history = EvolutionHistory()

    def _ledger(self, module: str) -> RouterLedger:
        ledger = self.module_ledgers.get(module)
        if ledger is None:
            ledger = RouterLedger()
            self.module_ledgers[module] = ledger
        return ledger

    def _memory(self, module: str) -> TrajectoryMemory:
        memory = self.module_memories.get(module)
        if memory is None:
            memory = TrajectoryMemory()
            self.module_memories[module] = memory
        return memory

    def _review_health(self, module: str) -> ReviewHealth:
        health = self.module_review_health.get(module)
        if health is None:
            health = ReviewHealth()
            self.module_review_health[module] = health
        return health

    def _remaining_edit_attempts(self) -> int | None:
        limit = int(getattr(self.runtime, "max_attempts", 0) or 0)
        if limit <= 0:
            return None
        used = int(self.state.get("edit_attempts_used") or 0)
        return max(0, limit - used)

    def _consume_edit_attempt(self) -> None:
        self.state["edit_attempts_used"] = int(self.state.get("edit_attempts_used") or 0) + 1

    def _init_state(self) -> int:
        start_round, imported = self.runtime.import_round("modular_rsi")
        if imported:
            self.state = dict(imported)
            raw_ledgers = self.state.get("module_ledgers")
            if isinstance(raw_ledgers, dict):
                self.module_ledgers = {
                    str(mod): RouterLedger.from_dict(val)
                    for mod, val in raw_ledgers.items()
                    if isinstance(val, dict)
                }
            elif isinstance(self.state.get("ledger"), dict):
                # Backward compatibility for archived runs prior to per-module ledger isolation.
                self.module_ledgers = {
                    mod: RouterLedger.from_dict(self.state["ledger"]) for mod in self.module_globs
                }
            raw_memories = self.state.get("module_memories")
            if isinstance(raw_memories, dict):
                self.module_memories = {
                    str(mod): TrajectoryMemory.from_dict(val)
                    for mod, val in raw_memories.items()
                    if isinstance(val, dict)
                }
            elif isinstance(self.state.get("memory"), dict):
                self.module_memories = {
                    mod: TrajectoryMemory.from_dict(self.state["memory"]) for mod in self.module_globs
                }
            raw_health = self.state.get("module_review_health")
            if isinstance(raw_health, dict):
                self.module_review_health = {
                    str(mod): ReviewHealth.from_dict(val)
                    for mod, val in raw_health.items()
                    if isinstance(val, dict)
                }
            elif isinstance(self.state.get("review_health"), dict):
                self.module_review_health = {
                    mod: ReviewHealth.from_dict(self.state["review_health"]) for mod in self.module_globs
                }
            self.backlog = ProposalBacklog.from_dict(self.state.get("backlog") or {})
            self.evo_history = EvolutionHistory(self.state.get("evo_history") or [])
            if self.metric is None and self.state.get("metric"):
                self.metric = str(self.state["metric"])
            if self.direction is None and self.state.get("direction"):
                self.direction = str(self.state["direction"])
            return int(self.state.get("round_index") or start_round)

        self.state = {
            "round_index": 0,
            "attempt_seq": 0,
            "edit_attempts_used": 0,
            "metric": self.metric,
            "direction": self.direction,
            "module_snapshots": {mod: self.root for mod in self.module_globs},
            "module_history": {mod: [self.root] for mod in self.module_globs},
            "module_windows_run": {mod: 0 for mod in self.module_globs},
            "module_last_batch": {},
            "module_done": {},
            "completed_windows": [],
            "integrated_snapshot": None,
            "integration_done": False,
            "retained_snapshots": [self.root],
            "eval_ids": list(self.state.get("eval_ids") or ()),
            "root_train_eval_id": None,
            "composition_conflicts": [],
            "val_scores": {},
            "val_eval_ids": {},
            "snapshot_rewards": {},
            "promotions": 0,
            "rollbacks": 0,
        }
        return 0

    def _sync_state(self) -> None:
        self.state["metric"] = self.metric
        self.state["direction"] = self.direction
        self.state["module_ledgers"] = {
            mod: ledger.to_dict() for mod, ledger in sorted(self.module_ledgers.items())
        }
        self.state["module_memories"] = {
            mod: memory.to_dict() for mod, memory in sorted(self.module_memories.items())
        }
        self.state["module_review_health"] = {
            mod: health.to_dict() for mod, health in sorted(self.module_review_health.items())
        }
        self.state["backlog"] = self.backlog.to_dict()
        self.state["evo_history"] = self.evo_history.to_list()

    def _persist_round(self) -> None:
        self._sync_state()
        idx = int(self.state.get("round_index") or 0)
        self.state["round_index"] = idx + 1
        snapshots = sorted(set(self.state.get("retained_snapshots") or [self.root]))
        self.runtime.commit_round("modular_rsi", idx, self.state, snapshots)

    def _next_attempt(self, suffix: str) -> str:
        seq = int(self.state.get("attempt_seq") or 0) + 1
        self.state["attempt_seq"] = seq
        return f"attempt-{seq}-{suffix}"

    def _record_eval_id(self, eval_id: str) -> None:
        eval_ids = self.state.setdefault("eval_ids", [])
        if eval_id not in eval_ids:
            eval_ids.append(eval_id)

    def _record_retained(self, snapshot_id: str) -> None:
        retained = self.state.setdefault("retained_snapshots", [self.root])
        if snapshot_id not in retained:
            retained.append(snapshot_id)

    def _batch_schedule(self, module_index: int, epoch: int) -> list[tuple[str, ...]]:
        ordered = list(self.train_ids)
        if self.config["shuffle_tasks"]:
            rng = random.Random(runtime_seed(self.runtime, self.config) + module_index * 1009 + epoch * 97)
            rng.shuffle(ordered)
        size = self.config["batch_size"]
        return [tuple(ordered[i:i + size]) for i in range(0, len(ordered), size)]

    def _call_role(
        self,
        *,
        slot: str,
        attempt: str,
        call_key: str,
        parent: str,
        report: dict[str, Any],
        request: dict[str, Any],
    ) -> DiagnosisReport:
        report_parent = str(report.get("snapshot_id") or parent)
        if self.runtime.parent(attempt) != report_parent:
            diag_attempt = self._next_attempt("diag")
            _start_control(self.runtime, diag_attempt, parent=report_parent)
        bound_request = {**request, "parent": self.runtime.state.view(report_parent), "rollout": report}
        return self.runtime.compute(
            call_key,
            self.runtime.operator_spec(slot),
            request=bound_request,
            target_snapshot_id=report_parent,
            slot=slot,
            role=slot,
        )

    def _run_batch_diagnoses(
        self,
        *,
        module: str,
        step_label: str,
        parent: str,
        rollout_report: dict[str, Any],
        scope_guard: ScopeGuard,
        routed,
    ) -> list[FindingRecord]:
        mod_files = _module_editable_paths(self.runtime, parent, scope_guard)
        contrast_jobs: list[tuple[str, dict[str, Any]]] = [
            (f"c{idx}", {"kind": "contrast", "item": item, "index": idx})
            for idx, item in enumerate(routed.contrast_items)
        ]
        efficiency_jobs: list[tuple[str, dict[str, Any]]] = [
            (f"e{idx}", {"kind": "efficiency", "item": item, "index": len(contrast_jobs) + idx})
            for idx, item in enumerate(routed.efficiency_items)
        ]
        if not contrast_jobs and not efficiency_jobs:
            return []

        diag_attempt = self._next_attempt(f"{module}-diag")
        _start_control(self.runtime, diag_attempt, parent=parent)
        direction = self.direction or "maximize"
        pass_threshold = self.config["pass_threshold"]
        diagnose_spec = self.runtime.operator_spec("diagnose")
        efficiency_spec = self.runtime.operator_spec("efficiency_analyzer")

        def submit_diag(job_id: str, payload: dict[str, Any], *, sync: bool):
            item: DiagnosisTask = payload["item"]
            kind = payload["kind"]
            call_key = f"{diag_attempt}:{job_id}:{kind}"
            if kind == "contrast":
                pass_block = (
                    item.pass_obs.render_markdown(
                        include_reward=True,
                        max_chars=self.config["max_trace_chars"],
                        pass_threshold=pass_threshold,
                        direction=direction,
                    )
                    if item.pass_obs is not None
                    else "(no passing roll available; perform single-sided failure diagnosis)"
                )
                fail_block = item.fail_obs.render_markdown(
                    include_reward=True,
                    max_chars=self.config["max_trace_chars"],
                    pass_threshold=pass_threshold,
                    direction=direction,
                )
                slot = "diagnose"
                spec = diagnose_spec
                req: Any = DiagnoseInput(
                    parent=self.runtime.state.view(parent),
                    rollout=rollout_report,
                    focus_paths=tuple(mod_files),
                    stage_notes={
                        "module": module,
                        "task_id": item.task_id,
                        "bucket": item.bucket,
                        "contrast_source": item.contrast_source,
                        "pass_block": pass_block,
                        "fail_block": fail_block,
                        "module_files": list(mod_files),
                        "max_evidence_chars": self.config["max_evidence_chars"],
                        "analyzer_max_attempts": self.config["analyzer_max_attempts"],
                    },
                )
            else:
                roll_block = item.fail_obs.render_markdown(
                    include_reward=True,
                    max_chars=self.config["max_trace_chars"],
                    pass_threshold=pass_threshold,
                    direction=direction,
                )
                slot = "efficiency_analyzer"
                spec = efficiency_spec
                req = {
                    "parent": self.runtime.state.view(parent),
                    "rollout": rollout_report,
                    "module": module,
                    "task_id": item.task_id,
                    "roll_block": roll_block,
                    "module_files": tuple(mod_files),
                    "max_evidence_chars": self.config["max_evidence_chars"],
                    "analyzer_max_attempts": self.config["analyzer_max_attempts"],
                }
            if sync:
                try:
                    val = self.runtime.compute(
                        call_key,
                        spec,
                        request=req,
                        target_snapshot_id=parent,
                        slot=slot,
                        role=slot,
                    )
                    return CallResult(call_key, value=val)
                except FAILURES as exc:
                    return CallResult(call_key, error=exc)
            return self.runtime.submit_compute(
                call_key,
                spec,
                request=req,
                target_snapshot_id=parent,
                slot=slot,
                role=slot,
            )

        def collect_records(jobs: list[tuple[str, dict[str, Any]]]) -> list[FindingRecord]:
            if not jobs:
                return []
            results = _run_parallel_calls(self.runtime, jobs, self.config["max_lanes"], submit_diag)
            out: list[FindingRecord] = []
            for job_id, payload in jobs:
                res = results.get(job_id)
                if res is None or res.failed:
                    if res is not None and isinstance(res.error, BudgetExhausted):
                        raise res.error
                    continue
                diag_report: DiagnosisReport = res.value
                plan = _decode_plan(diag_report)
                raw_finding = dict(plan.get("finding") or {})
                item = payload["item"]
                f_idx = int(payload["index"])
                fid = make_finding_id(step_label, module, item.task_id, f_idx)
                rec = FindingRecord(
                    finding_id=fid,
                    step=step_label,
                    module=module,
                    task_id=item.task_id,
                    lens=module if payload["kind"] == "contrast" else f"{module}:efficiency",
                    is_culprit=bool(raw_finding.get("is_culprit", False)),
                    fixable_now=bool(raw_finding.get("fixable_now", False)),
                    parse_status=str(raw_finding.get("parse_status") or PARSE_FAILED),
                    support_tasks=[item.task_id],
                    raw_finding=raw_finding,
                )
                self.backlog.add_finding(rec)
                out.append(rec)
            return out

        # Run correctness contrast diagnoses first; efficiency analysis is a secondary fallback
        # only when no fixable correctness culprit was identified (online_evo.py:1464-1476).
        records = collect_records(contrast_jobs)
        has_correctness_culprit = any(rec.is_culprit and rec.fixable_now for rec in records)
        if not has_correctness_culprit and efficiency_jobs:
            records.extend(collect_records(efficiency_jobs))
        return records

    def _route_and_cluster_findings(
        self,
        *,
        module: str,
        step_label: str,
        parent: str,
        rollout_report: dict[str, Any],
        scope_guard: ScopeGuard,
        records: list[FindingRecord],
    ) -> None:
        # Include both newly diagnosed findings and previously unplaced (e.g. unresolved cluster) findings.
        seen_ids: set[str] = set()
        culprits: list[FindingRecord] = []
        prior_unplaced: list[FindingRecord] = []
        for rec in self.backlog.findings.values():
            if rec.module == module and rec.is_culprit and rec.fixable_now:
                if not self.backlog.is_finding_placed(rec.finding_id):
                    prior_unplaced.append(rec)
        for rec in (*prior_unplaced, *records):
            if rec.finding_id in seen_ids:
                continue
            if rec.is_culprit and rec.fixable_now and not self.backlog.is_finding_placed(rec.finding_id):
                seen_ids.add(rec.finding_id)
                culprits.append(rec)
        if not culprits:
            return

        active_files = _module_editable_paths(self.runtime, parent, scope_guard)
        route_attempt = self._next_attempt(f"{module}-route")
        _start_control(self.runtime, route_attempt, parent=parent)
        if active_files:
            from corsi.algorithm.modular_rsi.operators.diagnose.modular_rsi_module_router import (
                ModularRSIModuleRouter,
            )

            routed_files = self.runtime.compute(
                f"{route_attempt}:module-router",
                ModularRSIModuleRouter(max_paths=max(1, len(active_files)), allowed_globs=tuple(active_files)),
                request={
                    "parent_view": self.runtime.view(parent),
                    "allowed_globs": tuple(active_files),
                },
                slot="module_router",
                role="module_router",
            )
            if routed_files:
                active_files = list(routed_files)

        for idx, rec in enumerate(culprits):
            route_diag = self._call_role(
                slot="module_router",
                attempt=route_attempt,
                call_key=f"{route_attempt}:route-{idx}",
                parent=parent,
                report=rollout_report,
                request={
                    "module": module,
                    "finding": rec.raw_finding,
                    "active_files": tuple(active_files),
                    "analyzer_max_attempts": self.config["analyzer_max_attempts"],
                },
            )
            plan = _decode_plan(route_diag)
            if not plan.get("valid") or not isinstance(plan.get("routing"), dict):
                self.backlog.record_disposition(rec.finding_id, "invalid_routing")
                continue

            rdata = plan["routing"]
            decision = RoutingDecision(
                lane=str(rdata.get("lane") or ""),
                action=str(rdata.get("action") or ""),
                target_file=str(rdata.get("target_file") or ""),
                behavioral_delta=str(rdata.get("behavioral_delta") or ""),
                causal_hypothesis=str(rdata.get("causal_hypothesis") or ""),
                rationale=str(rdata.get("rationale") or ""),
                other_module=str(rdata.get("other_module") or ""),
                dismissals=dict(rdata.get("dismissals") or {}),
            )
            if decision.lane == LANE_OUT_OF_SCOPE:
                self.backlog.record_disposition(rec.finding_id, f"out_of_scope:{decision.other_module}")
                continue

            pool = self.backlog.open_proposals(
                module,
                lane=decision.lane,
                target_file=decision.target_file if decision.lane == LANE_INCUMBENT else None,
            )
            linked = False
            unresolved = False
            for c_idx, existing in enumerate(pool):
                cmp_diag = self._call_role(
                    slot="proposal_clusterer",
                    attempt=route_attempt,
                    call_key=f"{route_attempt}:cmp-{idx}-{c_idx}",
                    parent=parent,
                    report=rollout_report,
                    request={
                        "module": module,
                        "delta": decision.behavioral_delta,
                        "hypothesis": decision.causal_hypothesis,
                        "proposal_id": existing.proposal_id,
                        "p_delta": existing.behavioral_delta,
                        "p_hypothesis": existing.causal_hypothesis,
                        "analyzer_max_attempts": self.config["analyzer_max_attempts"],
                    },
                )
                cmp_plan = _decode_plan(cmp_diag)
                same = cmp_plan.get("same")
                if same is None:
                    unresolved = True
                elif same:
                    self.backlog.link_finding(existing.proposal_id, rec, step=step_label)
                    linked = True
                    break

            if not linked and not unresolved:
                self.backlog.create_proposal(
                    module=module,
                    step=step_label,
                    routing=decision,
                    finding=rec,
                )

    def _run_gate1_checks(
        self,
        *,
        attempt: str,
        parent: str,
        mutation: dict[str, Any],
        before_files: dict[str, bytes],
        after_files: dict[str, bytes],
        changed_paths: list[str],
        action: str,
        target_file: str,
        rollout_report: dict[str, Any],
    ) -> list[str]:
        gate1_failures: list[str] = []
        if self.config["enable_program_check"]:
            ok_prog, prog_issues = run_program_check(after_files, changed_paths)
            if not ok_prog:
                gate1_failures.extend(prog_issues)
        if action:
            gate1_failures.extend(check_action_gate(action, target_file, changed_paths, before_files, after_files))
        filter_spec = self.runtime.operator_spec("filter")
        if filter_spec is not None:
            cand_id = str(mutation["snapshot_id"])
            diff_obj = self.runtime.state.diff(cand_id, against=parent)
            try:
                decision = self.runtime.compute(
                    f"{attempt}:filter",
                    filter_spec,
                    request=FilterInput(
                        parent=self.runtime.state.view(parent),
                        candidate=self.runtime.state.view(cand_id),
                        diff=diff_obj,
                        rollout=rollout_report,
                    ),
                    target_snapshot_id=cand_id,
                    slot="filter",
                    role="filter",
                )
            except BudgetExhausted:
                _finish_failed(self.runtime, attempt, self.runtime.stop_reason() or "budget_exhausted")
                raise
            if not bool(decision.accepted):
                gate1_failures.append(f"filter rejected: {str(decision.reason or '')}")
        return gate1_failures

    def _run_validation_gates(
        self,
        *,
        attempt: str,
        parent: str,
        mutation: dict[str, Any],
        module: str,
        intent: str,
        rollout_report: dict[str, Any],
        batch_ids: tuple[str, ...],
        batch_obs: list[RolloutObservation],
        scope_spec: ScopeSpec | None,
        scope_guard: ScopeGuard,
        action: str = "",
        target_file: str = "",
        skip_diff_review: bool = False,
        allow_repair: bool = True,
        seed_offset: int = 0,
        precomputed_gate1_failures: list[str] | None = None,
        precomputed_review: DiagnosisReport | None = None,
        precomputed_exec_report: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute ModularRSI's three Validation Gates with bounded repair rooted at base_parent."""
        base_parent = parent
        cur_attempt = attempt
        cur_parent = base_parent
        cur_mutation = mutation
        cur_cand = str(mutation["snapshot_id"])
        repairs_used = 0
        max_repairs = self.config["max_gate_repairs"] if allow_repair else 0
        health = self._review_health(module)
        direction = self.direction or "maximize"
        metric = self.metric or "score"

        while True:
            before_files = _snapshot_files(self.runtime, base_parent)
            after_files = _snapshot_files(self.runtime, cur_cand)
            diff_text, changed_paths = _build_unified_diff(before_files, after_files)

            # Gate 1: Program Check + Action Gate + CO-RSI Filter (resource_guard)
            if repairs_used == 0 and precomputed_gate1_failures is not None:
                gate1_failures = list(precomputed_gate1_failures)
            else:
                gate1_failures = self._run_gate1_checks(
                    attempt=cur_attempt,
                    parent=cur_parent,
                    mutation=cur_mutation,
                    before_files=before_files,
                    after_files=after_files,
                    changed_paths=changed_paths,
                    action=action,
                    target_file=target_file,
                    rollout_report=rollout_report,
                )

            if gate1_failures:
                if repairs_used < max_repairs:
                    repaired = self._attempt_gate_repair(
                        base_parent=base_parent,
                        cur_attempt=cur_attempt,
                        cur_parent=cur_parent,
                        cur_cand=cur_cand,
                        module=module,
                        gate_name="Program Check / Filter",
                        intent=intent,
                        failure_details="\n".join(gate1_failures),
                        diff_text=diff_text,
                        rollout_report=rollout_report,
                        scope_spec=scope_spec,
                        scope_guard=scope_guard,
                        repair_idx=repairs_used,
                    )
                    if repaired is not None:
                        cur_attempt, cur_parent, cur_mutation, cur_cand = repaired
                        repairs_used += 1
                        continue
                reason = "; ".join(gate1_failures)[:300]
                self.runtime.finish_attempt(
                    cur_attempt,
                    "rejected_filter",
                    f"program_check: {reason}",
                    parent=cur_parent,
                    candidate=cur_cand,
                )
                return {
                    "passed": False,
                    "ran": False,
                    "reason": f"program_check: {reason}",
                    "reject_class": "none",
                    "repair_brief": reason,
                    "attempt": cur_attempt,
                    "candidate_id": cur_cand,
                }

            # Gate 2: Reward-Blind Diff Review
            if self.config["enable_diff_review"] and not skip_diff_review:
                if repairs_used == 0 and precomputed_review is not None:
                    review_diag = precomputed_review
                else:
                    blind_summaries = "\n\n".join(
                        obs.render_markdown(include_reward=False, max_chars=800)
                        for obs in batch_obs[:6]
                    )
                    try:
                        review_diag = self._call_role(
                            slot="diff_reviewer",
                            attempt=cur_attempt,
                            call_key=f"{cur_attempt}:diff-review",
                            parent=cur_parent,
                            report=rollout_report,
                            request={
                                "module": module,
                                "intent": intent,
                                "diff_text": diff_text,
                                "reward_blind_trajectories": blind_summaries,
                                "analyzer_max_attempts": self.config["analyzer_max_attempts"],
                            },
                        )
                    except BudgetExhausted:
                        _finish_failed(self.runtime, cur_attempt, self.runtime.stop_reason() or "budget_exhausted")
                        raise
                rplan = _decode_plan(review_diag)
                verdict = rplan.get("verdict") if rplan.get("parsed") else None
                health.record(skipped=verdict is None)
                if verdict is None and health.tripped:
                    reason = "diff review circuit breaker tripped after repeated parse failures"
                    self.runtime.finish_attempt(
                        cur_attempt,
                        "rejected_filter",
                        reason,
                        parent=cur_parent,
                        candidate=cur_cand,
                    )
                    return {
                        "passed": False,
                        "ran": False,
                        "reason": reason,
                        "reject_class": "none",
                        "repair_brief": "",
                        "attempt": cur_attempt,
                        "candidate_id": cur_cand,
                    }
                if isinstance(verdict, dict) and verdict.get("decision") == "reject":
                    r_class = str(verdict.get("reject_class") or "proposal")
                    r_reason = str(verdict.get("reason") or "rejected by diff review")
                    r_brief = str(verdict.get("repair_brief") or r_reason)
                    self.runtime.finish_attempt(
                        cur_attempt,
                        "rejected_filter",
                        f"diff_review({r_class}): {r_reason}",
                        parent=cur_parent,
                        candidate=cur_cand,
                    )
                    return {
                        "passed": False,
                        "ran": False,
                        "reason": r_reason,
                        "reject_class": r_class,
                        "repair_brief": r_brief,
                        "attempt": cur_attempt,
                        "candidate_id": cur_cand,
                    }

            # Gate 3: Execution Validation (Paper Sec 3.5: sample tasks from current batch)
            ran_execution = not (self.config["enable_execution_validation"] and batch_ids)
            if self.config["enable_execution_validation"] and batch_ids:
                if repairs_used == 0 and precomputed_exec_report is not None:
                    exec_report = precomputed_exec_report
                else:
                    sample_k = min(self.config["execution_val_samples"], len(batch_ids))
                    rng = random.Random(runtime_seed(self.runtime, self.config) + seed_offset + repairs_used * 31)
                    sample_ids = tuple(rng.sample(list(batch_ids), sample_k))
                    try:
                        exec_report = self.runtime.evaluate(
                            f"{cur_attempt}:execval",
                            cur_cand,
                            "train",
                            attempt=cur_attempt,
                            task_ids=sample_ids,
                        )
                    except BudgetExhausted:
                        _finish_failed(self.runtime, cur_attempt, self.runtime.stop_reason() or "budget_exhausted")
                        raise
                ran_execution = True
                self._record_eval_id(exec_report["evaluation_id"])
                exec_obs = extract_observations_from_report(
                    exec_report,
                    metric=metric,
                    direction=direction,
                    roll_offset=0,
                    max_trace_chars=self.config["max_trace_chars"],
                )
                crashes: list[str] = []
                for obs in exec_obs:
                    broken, break_reason = is_execution_code_break(obs)
                    if broken:
                        crashes.append(break_reason)
                if crashes:
                    if repairs_used < max_repairs:
                        repaired = self._attempt_gate_repair(
                            base_parent=base_parent,
                            cur_attempt=cur_attempt,
                            cur_parent=cur_parent,
                            cur_cand=cur_cand,
                            module=module,
                            gate_name="Execution Validation",
                            intent=intent,
                            failure_details="\n".join(crashes),
                            diff_text=diff_text,
                            rollout_report=rollout_report,
                            scope_spec=scope_spec,
                            scope_guard=scope_guard,
                            repair_idx=repairs_used,
                        )
                        if repaired is not None:
                            cur_attempt, cur_parent, cur_mutation, cur_cand = repaired
                            repairs_used += 1
                            skip_diff_review = False
                            continue
                    crash_text = "; ".join(crashes)[:300]
                    self.runtime.finish_attempt(
                        cur_attempt,
                        "rejected_filter",
                        f"execution_validation: {crash_text}",
                        parent=cur_parent,
                        candidate=cur_cand,
                    )
                    return {
                        "passed": False,
                        "ran": True,
                        "reason": f"execution_validation: {crash_text}",
                        "reject_class": "none",
                        "repair_brief": crash_text,
                        "attempt": cur_attempt,
                        "candidate_id": cur_cand,
                    }

            return {
                "passed": True,
                "ran": ran_execution,
                "reason": "passed all validation gates",
                "reject_class": "none",
                "repair_brief": "",
                "attempt": cur_attempt,
                "parent_id": cur_parent,
                "candidate_id": cur_cand,
                "mutation": cur_mutation,
                "changed_paths": changed_paths,
            }

    def _attempt_gate_repair(
        self,
        *,
        base_parent: str,
        cur_attempt: str,
        cur_parent: str,
        cur_cand: str,
        module: str,
        gate_name: str,
        intent: str,
        failure_details: str,
        diff_text: str,
        rollout_report: dict[str, Any],
        scope_spec: ScopeSpec | None,
        scope_guard: ScopeGuard,
        repair_idx: int,
    ) -> tuple[str, str, dict[str, Any], str] | None:
        self.runtime.finish_attempt(
            cur_attempt,
            "rejected_filter",
            f"{gate_name} failed (triggering repair {repair_idx + 1})",
            parent=cur_parent,
            candidate=cur_cand,
        )
        rep_attempt = self._next_attempt(f"{module}-fix{repair_idx + 1}")
        self.runtime.start(rep_attempt, parent=cur_cand)
        repair_prompt = prompt_templates.GATE_REPAIR_TEMPLATE.format(
            module=module,
            gate_name=gate_name,
            intent=intent,
            failure_details=failure_details,
            diff_text=diff_text,
        )
        rep_diag = DiagnosisReport(
            parent_snapshot_id=cur_cand,
            summary=repair_prompt,
            plan=json.dumps({"mode": "gate_repair", "module": module, "gate": gate_name}, ensure_ascii=False),
        )
        optimize_spec = self.runtime.operator_spec("optimize")
        try:
            rep_snap, rep_receipt = self.runtime.edit(
                f"{rep_attempt}:optimize",
                cur_cand,
                optimize_spec,
                request=rep_diag,
                origin_parent_id=cur_cand,
                slot="optimize",
                scope_override=scope_spec,
            )
            rep_mut, _ = _mutation_from_edit(self.runtime, cur_cand, rep_snap, rep_receipt)
        except BudgetExhausted:
            _finish_failed(self.runtime, rep_attempt, self.runtime.stop_reason() or "budget_exhausted")
            raise
        except FAILURES as exc:
            _finish_failed(self.runtime, rep_attempt, str(exc))
            return None
        new_cand = rep_mut.get("snapshot_id")
        if new_cand is None:
            _finish_no_change(self.runtime, rep_attempt, cur_cand, f"Repair produced no edits for {gate_name}")
            return None

        # Deterministically squash (base_parent -> new_cand) onto base_parent (zero extra LLM calls)
        # so Gate 1/2 Filter/Diff Review inspect the complete diff and retain_update preserves base_parent lineage.
        base_files = _snapshot_files(self.runtime, base_parent)
        repaired_files = _snapshot_files(self.runtime, str(new_cand))
        writes: dict[str, bytes] = {}
        deletes: list[str] = []
        for path in sorted(set(base_files) | set(repaired_files)):
            if base_files.get(path) == repaired_files.get(path):
                continue
            if scope_guard.resolve(path) != "editable":
                continue
            if path in repaired_files:
                writes[path] = repaired_files[path]
            else:
                deletes.append(path)

        self.runtime.finish_attempt(
            rep_attempt,
            "rejected_filter",
            f"re-rooted {gate_name} repair onto base_parent {base_parent[:12]}",
            parent=cur_cand,
            candidate=str(new_cand),
        )
        if not writes and not deletes:
            return None

        squash_attempt = self._next_attempt(f"{module}-fix{repair_idx + 1}-base")
        self.runtime.start(squash_attempt, parent=base_parent)
        squash_diag = _build_rebase_diagnosis(
            base_parent,
            writes,
            deletes,
            f"Consolidate {gate_name} repair onto {base_parent[:12]}",
        )
        try:
            squash_snap, squash_receipt = self.runtime.edit(
                f"{squash_attempt}:optimize",
                base_parent,
                optimize_spec,
                request=squash_diag,
                origin_parent_id=base_parent,
                slot="optimize",
                scope_override=scope_spec,
            )
            squash_mut, _ = _mutation_from_edit(self.runtime, base_parent, squash_snap, squash_receipt)
        except BudgetExhausted:
            _finish_failed(self.runtime, squash_attempt, self.runtime.stop_reason() or "budget_exhausted")
            raise
        except FAILURES as exc:
            _finish_failed(self.runtime, squash_attempt, str(exc))
            return None
        squash_cand = squash_mut.get("snapshot_id")
        if squash_cand is None:
            _finish_no_change(self.runtime, squash_attempt, base_parent, "Consolidated repair produced no diff")
            return None
        self.runtime.record_candidate(squash_attempt, base_parent, squash_mut, rollout_report)
        return squash_attempt, base_parent, squash_mut, str(squash_cand)

    def _implement_and_gate_lane(
        self,
        *,
        module: str,
        step_label: str,
        parent: str,
        proposal: ProposalRecord,
        rollout_report: dict[str, Any],
        batch_ids: tuple[str, ...],
        batch_obs: list[RolloutObservation],
        scope_spec: ScopeSpec | None,
        scope_guard: ScopeGuard,
        repair_brief: str = "",
        retry_tag: str = "",
    ) -> dict[str, Any]:
        suffix = f"{module}-{proposal.lane}" + (f"-{retry_tag}" if retry_tag else "")
        attempt = self._next_attempt(suffix)
        self.runtime.start(attempt, parent=parent)
        history_text = self.evo_history.render_for_module(module)
        brief_text = _format_proposal_brief(
            module,
            proposal,
            self.backlog,
            history_text,
            editable_globs=self.module_globs.get(module, ()),
            repair_brief=repair_brief,
        )
        diag = DiagnosisReport(
            parent_snapshot_id=parent,
            summary=brief_text,
            plan=json.dumps(
                {
                    "mode": "implement_proposal",
                    "module": module,
                    "proposal_id": proposal.proposal_id,
                    "lane": proposal.lane,
                    "action": proposal.action,
                },
                ensure_ascii=False,
            ),
        )
        try:
            cand_snap, receipt = self.runtime.edit(
                f"{attempt}:optimize",
                parent,
                self.runtime.operator_spec("optimize"),
                request=diag,
                origin_parent_id=parent,
                slot="optimize",
                scope_override=scope_spec,
            )
            mutation, _ = _mutation_from_edit(self.runtime, parent, cand_snap, receipt)
        except BudgetExhausted:
            _finish_failed(self.runtime, attempt, self.runtime.stop_reason() or "budget_exhausted")
            raise
        except FAILURES as exc:
            _finish_failed(self.runtime, attempt, str(exc))
            return {
                "proposal": proposal,
                "passed": False,
                "ran": False,
                "attempted": True,
                "reason": str(exc),
                "reject_class": "none",
                "repair_brief": str(exc),
                "candidate_id": None,
                "attempt": attempt,
            }

        cand_id = mutation.get("snapshot_id")
        if cand_id is None:
            _finish_no_change(self.runtime, attempt, parent, f"No edits for proposal {proposal.proposal_id}")
            return {
                "proposal": proposal,
                "passed": False,
                "ran": False,
                "attempted": True,
                "reason": "no_change",
                "reject_class": "none",
                "repair_brief": "Editor produced no file modifications; implement the concrete behavioral delta.",
                "candidate_id": None,
                "attempt": attempt,
            }

        self.runtime.record_candidate(attempt, parent, mutation, rollout_report)
        gate_res = self._run_validation_gates(
            attempt=attempt,
            parent=parent,
            mutation=mutation,
            module=module,
            intent=f"{proposal.behavioral_delta} | {proposal.causal_hypothesis}",
            rollout_report=rollout_report,
            batch_ids=batch_ids,
            batch_obs=batch_obs,
            scope_spec=scope_spec,
            scope_guard=scope_guard,
            action=proposal.action,
            target_file=proposal.target_file,
            seed_offset=int(attempt.split("-")[1]) * 17,
        )
        gate_res["proposal"] = proposal
        gate_res["attempted"] = True
        return gate_res

    def _implement_and_gate_batch(
        self,
        *,
        module: str,
        step_label: str,
        parent: str,
        items: list[tuple[ProposalRecord, str, str]],
        rollout_report: dict[str, Any],
        batch_ids: tuple[str, ...],
        batch_obs: list[RolloutObservation],
        scope_spec: ScopeSpec | None,
        scope_guard: ScopeGuard,
    ) -> dict[str, dict[str, Any]]:
        """Run Optimize + Gate 2 Diff Review + Gate 3 Execution Validation concurrently across lanes."""
        outcomes: dict[str, dict[str, Any]] = {}
        if not items:
            return outcomes
        if len(items) == 1 or self.config["max_lanes"] <= 1:
            for prop, repair_brief, retry_tag in items:
                outcomes[prop.proposal_id] = self._implement_and_gate_lane(
                    module=module,
                    step_label=step_label,
                    parent=parent,
                    proposal=prop,
                    rollout_report=rollout_report,
                    batch_ids=batch_ids,
                    batch_obs=batch_obs,
                    scope_spec=scope_spec,
                    scope_guard=scope_guard,
                    repair_brief=repair_brief,
                    retry_tag=retry_tag,
                )
            return outcomes

        prepared_attempts: dict[str, tuple[str, ProposalRecord, DiagnosisReport]] = {}
        lane_jobs: list[tuple[str, ProposalRecord]] = []
        history_text = self.evo_history.render_for_module(module)
        for prop, repair_brief, retry_tag in items:
            suffix = f"{module}-{prop.lane}" + (f"-{retry_tag}" if retry_tag else "")
            att = self._next_attempt(suffix)
            self.runtime.start(att, parent=parent)
            brief_text = _format_proposal_brief(
                module,
                prop,
                self.backlog,
                history_text,
                editable_globs=self.module_globs.get(module, ()),
                repair_brief=repair_brief,
            )
            diag = DiagnosisReport(
                parent_snapshot_id=parent,
                summary=brief_text,
                plan=json.dumps(
                    {
                        "mode": "implement_proposal",
                        "module": module,
                        "proposal_id": prop.proposal_id,
                        "lane": prop.lane,
                        "action": prop.action,
                    },
                    ensure_ascii=False,
                ),
            )
            prepared_attempts[prop.proposal_id] = (att, prop, diag)
            lane_jobs.append((prop.proposal_id, prop))

        optimize_spec = self.runtime.operator_spec("optimize")

        def submit_opt(pid: str, prop: ProposalRecord, *, sync: bool):
            att, _, diag = prepared_attempts[pid]
            if sync:
                try:
                    val = self.runtime.edit(
                        f"{att}:optimize",
                        parent,
                        optimize_spec,
                        request=diag,
                        origin_parent_id=parent,
                        slot="optimize",
                        scope_override=scope_spec,
                    )
                    return CallResult(f"{att}:optimize", value=val)
                except BudgetExhausted:
                    _finish_failed(self.runtime, att, self.runtime.stop_reason() or "budget_exhausted")
                    raise
                except FAILURES as exc:
                    return CallResult(f"{att}:optimize", error=exc)
            return self.runtime.submit_edit(
                f"{att}:optimize",
                parent,
                optimize_spec,
                request=diag,
                origin_parent_id=parent,
                slot="optimize",
                scope_override=scope_spec,
            )

        try:
            opt_results = _run_parallel_calls(self.runtime, lane_jobs, self.config["max_lanes"], submit_opt)
        except BudgetExhausted:
            stop_msg = self.runtime.stop_reason() or "budget_exhausted"
            for att, _, _ in prepared_attempts.values():
                _finish_failed(self.runtime, att, stop_msg)
            raise

        # Gate 1 (local AST + action_gate + filter) and candidate triage
        candidates: dict[str, tuple[str, ProposalRecord, dict[str, Any], list[str], str]] = {}
        before_files = _snapshot_files(self.runtime, parent)
        for prop, _, _ in items:
            pid = prop.proposal_id
            prepared = prepared_attempts.get(pid)
            if prepared is None:
                continue
            att = prepared[0]
            res = opt_results.get(pid)
            if res is None or res.failed:
                if res is not None and isinstance(res.error, BudgetExhausted):
                    _finish_failed(self.runtime, att, self.runtime.stop_reason() or "budget_exhausted")
                    raise res.error
                err_msg = str(res.error) if res is not None else "optimize failed"
                _finish_failed(self.runtime, att, err_msg)
                outcomes[pid] = {
                    "proposal": prop,
                    "passed": False,
                    "ran": False,
                    "attempted": True,
                    "reason": err_msg,
                    "reject_class": "none",
                    "repair_brief": err_msg,
                    "candidate_id": None,
                    "attempt": att,
                }
                continue
            cand_snap, receipt = res.value
            mut, _ = _mutation_from_edit(self.runtime, parent, cand_snap, receipt)
            cand_id = mut.get("snapshot_id")
            if cand_id is None:
                _finish_no_change(self.runtime, att, parent, f"No edits for {pid}")
                outcomes[pid] = {
                    "proposal": prop,
                    "passed": False,
                    "ran": False,
                    "attempted": True,
                    "reason": "no_change",
                    "reject_class": "none",
                    "repair_brief": "No edits applied; provide concrete changes.",
                    "candidate_id": None,
                    "attempt": att,
                }
                continue
            self.runtime.record_candidate(att, parent, mut, rollout_report)
            after_files = _snapshot_files(self.runtime, str(cand_id))
            diff_text, changed_paths = _build_unified_diff(before_files, after_files)
            g1_failures = self._run_gate1_checks(
                attempt=att,
                parent=parent,
                mutation=mut,
                before_files=before_files,
                after_files=after_files,
                changed_paths=changed_paths,
                action=prop.action,
                target_file=prop.target_file,
                rollout_report=rollout_report,
            )
            candidates[pid] = (att, prop, mut, g1_failures, diff_text)

        # Parallel Gate 2 (Reward-Blind Diff Review) across all Gate-1-passing lanes
        precomputed_reviews: dict[str, DiagnosisReport] = {}
        g1_clean_pids = [pid for pid, (_, _, _, g1_fail, _) in candidates.items() if not g1_fail]
        if self.config["enable_diff_review"] and len(g1_clean_pids) > 1:
            blind_summaries = "\n\n".join(
                obs.render_markdown(include_reward=False, max_chars=800) for obs in batch_obs[:6]
            )
            review_jobs = [(pid, candidates[pid]) for pid in g1_clean_pids]
            report_parent = str(rollout_report.get("snapshot_id") or parent)
            reviewer_spec = self.runtime.operator_spec("diff_reviewer")

            def submit_review(pid: str, payload, *, sync: bool):
                att, prop, _, _, diff_text = payload
                if self.runtime.parent(att) != report_parent:
                    diag_att = self._next_attempt("diag")
                    _start_control(self.runtime, diag_att, parent=report_parent)
                req = {
                    "parent": self.runtime.state.view(report_parent),
                    "rollout": rollout_report,
                    "module": module,
                    "intent": f"{prop.behavioral_delta} | {prop.causal_hypothesis}",
                    "diff_text": diff_text,
                    "reward_blind_trajectories": blind_summaries,
                    "analyzer_max_attempts": self.config["analyzer_max_attempts"],
                }
                key = f"{att}:diff-review"
                if sync:
                    try:
                        val = self.runtime.compute(
                            key,
                            reviewer_spec,
                            request=req,
                            target_snapshot_id=report_parent,
                            slot="diff_reviewer",
                            role="diff_reviewer",
                        )
                        return CallResult(key, value=val)
                    except BudgetExhausted:
                        _finish_failed(self.runtime, att, self.runtime.stop_reason() or "budget_exhausted")
                        raise
                    except FAILURES as exc:
                        return CallResult(key, error=exc)
                return self.runtime.submit_compute(
                    key,
                    reviewer_spec,
                    request=req,
                    target_snapshot_id=report_parent,
                    slot="diff_reviewer",
                    role="diff_reviewer",
                )

            rev_results = _run_parallel_calls(self.runtime, review_jobs, self.config["max_lanes"], submit_review)
            for pid, res in rev_results.items():
                if res.failed:
                    if isinstance(res.error, BudgetExhausted):
                        stop_msg = self.runtime.stop_reason() or "budget_exhausted"
                        _finish_failed(self.runtime, candidates[pid][0], stop_msg)
                        raise res.error
                    continue
                precomputed_reviews[pid] = res.value

        # Parallel Gate 3 (Execution Validation) across all Gate-2-passing lanes
        precomputed_execs: dict[str, dict[str, Any]] = {}
        if self.config["enable_execution_validation"] and batch_ids:
            exec_jobs: list[tuple[str, str, str, str, tuple[str, ...]]] = []
            for pid in g1_clean_pids:
                att, _, mut, _, _ = candidates[pid]
                if self.config["enable_diff_review"]:
                    rev = precomputed_reviews.get(pid)
                    if rev is None:
                        continue
                    rplan = _decode_plan(rev)
                    verdict = rplan.get("verdict") if rplan.get("parsed") else None
                    if isinstance(verdict, dict) and verdict.get("decision") == "reject":
                        continue
                sample_k = min(self.config["execution_val_samples"], len(batch_ids))
                seed_offset = int(att.split("-")[1]) * 17
                rng = random.Random(runtime_seed(self.runtime, self.config) + seed_offset)
                sample_ids = tuple(rng.sample(list(batch_ids), sample_k))
                exec_jobs.append((pid, f"{att}:execval", str(mut["snapshot_id"]), att, sample_ids))
            if len(exec_jobs) > 1:
                try:
                    precomputed_execs = _run_parallel_evaluations(self.runtime, exec_jobs, self.config["max_lanes"])
                except BudgetExhausted:
                    stop_msg = self.runtime.stop_reason() or "budget_exhausted"
                    for _pid, _, _, att, _ in exec_jobs:
                        _finish_failed(self.runtime, att, stop_msg)
                    raise

        for prop, _, _ in items:
            pid = prop.proposal_id
            if pid not in candidates:
                continue
            att, _, mut, g1_failures, _ = candidates[pid]
            gate_res = self._run_validation_gates(
                attempt=att,
                parent=parent,
                mutation=mut,
                module=module,
                intent=f"{prop.behavioral_delta} | {prop.causal_hypothesis}",
                rollout_report=rollout_report,
                batch_ids=batch_ids,
                batch_obs=batch_obs,
                scope_spec=scope_spec,
                scope_guard=scope_guard,
                action=prop.action,
                target_file=prop.target_file,
                seed_offset=int(att.split("-")[1]) * 17,
                precomputed_gate1_failures=g1_failures,
                precomputed_review=precomputed_reviews.get(pid),
                precomputed_exec_report=precomputed_execs.get(pid),
            )
            gate_res["proposal"] = prop
            gate_res["attempted"] = True
            outcomes[pid] = gate_res
        return outcomes

    def _run_two_lane_window(
        self,
        *,
        module: str,
        epoch: int,
        step_label: str,
        parent: str,
        rollout_report: dict[str, Any],
        batch_ids: tuple[str, ...],
        batch_obs: list[RolloutObservation],
        scope_spec: ScopeSpec | None,
        scope_guard: ScopeGuard,
    ) -> str:
        remaining = self._remaining_edit_attempts()
        if remaining is not None and remaining <= 0:
            return parent
        lane_limit = self.config["max_lanes"] if remaining is None else min(self.config["max_lanes"], remaining)
        picks = self.backlog.select_portfolio(
            module,
            max_lanes=lane_limit,
            seed=runtime_seed(self.runtime, self.config),
        )
        if not picks:
            return parent

        for prop in picks:
            self._consume_edit_attempt()
            self.backlog.transition(prop.proposal_id, step=step_label, target_state=STATE_SELECTED, reason="portfolio")
            self.backlog.transition(
                prop.proposal_id,
                step=step_label,
                target_state=STATE_ATTEMPTED,
                reason="implemented",
            )

        lane_outcomes = self._implement_and_gate_batch(
            module=module,
            step_label=step_label,
            parent=parent,
            items=[(prop, "", "") for prop in picks],
            rollout_report=rollout_report,
            batch_ids=batch_ids,
            batch_obs=batch_obs,
            scope_spec=scope_spec,
            scope_guard=scope_guard,
        )

        # Bounded Second Implementer loop strictly for Diff Review implementation rejections
        # (two_lane.py:51-73, 94-106). Supports max_impl_retries >= 2 and parallel retries.
        while True:
            retry_items: list[tuple[ProposalRecord, str, str]] = []
            for prop in picks:
                outcome = lane_outcomes.get(prop.proposal_id)
                if outcome is None or outcome.get("passed"):
                    continue
                if outcome.get("reject_class") != "implementation":
                    continue
                if prop.attempts >= self.config["max_impl_retries"]:
                    continue
                self.backlog.transition(
                    prop.proposal_id,
                    step=step_label,
                    target_state=STATE_REJECTED_IMPLEMENTATION,
                    reason=str(outcome.get("reason") or "implementation rejected"),
                    taboo_after_attempts=self.config["max_impl_retries"],
                )
                self.backlog.transition(
                    prop.proposal_id,
                    step=step_label,
                    target_state=STATE_SELECTED,
                    reason="second implementer retry",
                )
                self.backlog.transition(
                    prop.proposal_id,
                    step=step_label,
                    target_state=STATE_ATTEMPTED,
                    reason=f"second implementer attempt {prop.attempts + 1}",
                )
                retry_brief = str(outcome.get("repair_brief") or outcome.get("reason") or "")
                retry_items.append((prop, retry_brief, f"retry{prop.attempts}"))
            if not retry_items:
                break
            retried = self._implement_and_gate_batch(
                module=module,
                step_label=step_label,
                parent=parent,
                items=retry_items,
                rollout_report=rollout_report,
                batch_ids=batch_ids,
                batch_obs=batch_obs,
                scope_spec=scope_spec,
                scope_guard=scope_guard,
            )
            for pid, retry_outcome in retried.items():
                retry_outcome["retried"] = True
                lane_outcomes[pid] = retry_outcome

        # Close failed lanes & settle per-module ledger (only penalize when candidate actually ran)
        ledger = self._ledger(module)
        passing_by_lane: dict[str, dict[str, Any]] = {}
        for prop in picks:
            outcome = lane_outcomes.get(prop.proposal_id) or {}
            if outcome.get("passed"):
                passing_by_lane[prop.lane] = outcome
                continue
            r_class = str(outcome.get("reject_class") or "none")
            reason = str(outcome.get("reason") or "failed validation gates")
            target_state = STATE_REJECTED_PROPOSAL if r_class == "proposal" else STATE_REJECTED_IMPLEMENTATION
            self.backlog.transition(
                prop.proposal_id,
                step=step_label,
                target_state=target_state,
                reason=reason,
                taboo_after_attempts=self.config["max_impl_retries"],
            )
            if r_class == "implementation" and prop.attempts >= self.config["max_impl_retries"]:
                self.backlog.transition(
                    prop.proposal_id,
                    step=step_label,
                    target_state=STATE_TABOO,
                    reason="exhausted implementation retries",
                    taboo_after_attempts=self.config["max_impl_retries"],
                )
            self.evo_history.record(
                epoch=epoch,
                module=module,
                change=prop.behavioral_delta,
                verdict=STATE_TABOO if prop.state == STATE_TABOO else target_state,
                proposal_id=prop.proposal_id,
            )
            if outcome.get("ran"):
                for task_id in prop.support_tasks:
                    ledger.record_reflection(task_id, made_progress=False)

        if not passing_by_lane:
            return parent

        # Promotion & Rebase (promotion.py + rebase.py)
        ordered_lanes = plan_lane_promotion_order(
            list(passing_by_lane),
            novelty_first=self.config["novelty_first"],
        )
        current_head = parent
        old_parent_files = _snapshot_files(self.runtime, parent)

        for idx, lane in enumerate(ordered_lanes):
            outcome = passing_by_lane.get(lane)
            if outcome is None:
                continue
            prop: ProposalRecord = outcome["proposal"]
            if idx == 0:
                cand_id = str(outcome["candidate_id"])
                self.runtime.retain(
                    f"modular_rsi:{outcome['attempt']}:retain",
                    cand_id,
                    parents=(str(outcome["parent_id"]),),
                    kind="promoted",
                    reason=f"ModularRSI promoted {prop.proposal_id} ({lane})",
                )
                self.runtime.retain_update(
                    str(outcome["attempt"]),
                    str(outcome["parent_id"]),
                    cand_id,
                    f"ModularRSI promoted {prop.proposal_id} ({lane})",
                )
                self._record_retained(cand_id)
                self.backlog.transition(prop.proposal_id, step=step_label, target_state=STATE_PROMOTED, reason=cand_id)
                self.evo_history.record(
                    epoch=epoch,
                    module=module,
                    change=prop.behavioral_delta,
                    verdict="promoted",
                    proposal_id=prop.proposal_id,
                    snapshot_id=cand_id,
                )
                for task_id in prop.support_tasks:
                    ledger.record_reflection(task_id, made_progress=True)
                self.state["promotions"] = int(self.state.get("promotions") or 0) + 1
                current_head = cand_id
                continue

            # Rebase second lane onto newly promoted current_head
            lane_cand = str(outcome["candidate_id"])
            rebase_plan = compute_disjoint_rebase(
                old_parent_files,
                _snapshot_files(self.runtime, current_head),
                _snapshot_files(self.runtime, lane_cand),
            )
            if rebase_plan.conflicts:
                reason = "rebase conflict on files: " + ", ".join(rebase_plan.conflicts)
                self.runtime.finish_attempt(
                    str(outcome["attempt"]),
                    "rejected_filter",
                    reason,
                    parent=str(outcome["parent_id"]),
                    candidate=lane_cand,
                )
                self.backlog.transition(
                    prop.proposal_id,
                    step=step_label,
                    target_state=STATE_REJECTED_IMPLEMENTATION,
                    reason=reason,
                    taboo_after_attempts=self.config["max_impl_retries"],
                )
                continue
            if rebase_plan.absorbed:
                reason = "absorbed by first promoted lane"
                self.runtime.finish_attempt(
                    str(outcome["attempt"]),
                    "rejected_filter",
                    reason,
                    parent=str(outcome["parent_id"]),
                    candidate=lane_cand,
                )
                self.backlog.transition(
                    prop.proposal_id,
                    step=step_label,
                    target_state=STATE_SUPERSEDED,
                    reason=reason,
                )
                continue

            # Close original pre-rebase attempt cleanly before creating rebased attempt on current_head
            self.runtime.finish_attempt(
                str(outcome["attempt"]),
                "rejected_filter",
                f"superseded by rebased attempt onto {current_head}",
                parent=str(outcome["parent_id"]),
                candidate=lane_cand,
            )
            rb_attempt = self._next_attempt(f"{module}-{lane}-rebase")
            self.runtime.start(rb_attempt, parent=current_head)
            rb_diag = _build_rebase_diagnosis(
                current_head,
                rebase_plan.merged_writes,
                rebase_plan.merged_deletes,
                f"Rebase {prop.proposal_id} ({lane}) onto {current_head}",
            )
            rb_snap, rb_receipt = self.runtime.edit(
                f"{rb_attempt}:optimize",
                current_head,
                self.runtime.operator_spec("optimize"),
                request=rb_diag,
                origin_parent_id=current_head,
                slot="optimize",
                scope_override=scope_spec,
            )
            rb_mut, _ = _mutation_from_edit(self.runtime, current_head, rb_snap, rb_receipt)
            rb_cand = rb_mut.get("snapshot_id")
            if rb_cand is None:
                _finish_no_change(self.runtime, rb_attempt, current_head, "Rebase produced no diff")
                self.backlog.transition(
                    prop.proposal_id,
                    step=step_label,
                    target_state=STATE_SUPERSEDED,
                    reason="empty rebase",
                )
                continue

            self.runtime.record_candidate(rb_attempt, current_head, rb_mut, rollout_report)
            skip_review = "diff_review" in rebase_plan.gates_reused
            rb_gate = self._run_validation_gates(
                attempt=rb_attempt,
                parent=current_head,
                mutation=rb_mut,
                module=module,
                intent=f"{prop.behavioral_delta} (rebased)",
                rollout_report=rollout_report,
                batch_ids=batch_ids,
                batch_obs=batch_obs,
                scope_spec=scope_spec,
                scope_guard=scope_guard,
                skip_diff_review=skip_review,
                allow_repair=False,
                seed_offset=int(rb_attempt.split("-")[1]) * 19,
            )
            if rb_gate.get("passed"):
                promoted_rb = str(rb_gate["candidate_id"])
                self.runtime.retain_update(
                    str(rb_gate["attempt"]),
                    str(rb_gate["parent_id"]),
                    promoted_rb,
                    f"ModularRSI promoted rebased {prop.proposal_id} ({lane})",
                )
                self._record_retained(promoted_rb)
                self.backlog.transition(
                    prop.proposal_id,
                    step=step_label,
                    target_state=STATE_PROMOTED,
                    reason=promoted_rb,
                )
                self.evo_history.record(
                    epoch=epoch,
                    module=module,
                    change=prop.behavioral_delta,
                    verdict="promoted",
                    proposal_id=prop.proposal_id,
                    snapshot_id=promoted_rb,
                )
                for task_id in prop.support_tasks:
                    ledger.record_reflection(task_id, made_progress=True)
                self.state["promotions"] = int(self.state.get("promotions") or 0) + 1
                current_head = promoted_rb
            else:
                self.backlog.transition(
                    prop.proposal_id,
                    step=step_label,
                    target_state=STATE_REJECTED_IMPLEMENTATION,
                    reason=str(rb_gate.get("reason") or "rebased candidate failed gates"),
                    taboo_after_attempts=self.config["max_impl_retries"],
                )

        return current_head

    def _maybe_confirm_rollback(self, module: str, current_snapshot: str, epoch: int) -> str:
        if not self.config["enable_confirm_rollback"] or current_snapshot == self.root:
            return current_snapshot
        rewards_map = self.state.get("snapshot_rewards") or {}
        base_rewards = rewards_map.get(self.root) or {}
        cand_rewards = rewards_map.get(current_snapshot) or {}
        regression = evaluate_paired_regression(
            base_rewards,
            cand_rewards,
            min_shared=self.config["confirm_min_shared"],
            margin=self.config["confirm_margin"],
        )
        if regression is None:
            return current_snapshot
        history = list((self.state.get("module_history") or {}).get(module) or [self.root])
        rollback_target = history[-2] if len(history) >= 2 else self.root
        if len(history) >= 2:
            history.pop()
        self.state["module_history"][module] = history
        self.state["rollbacks"] = int(self.state.get("rollbacks") or 0) + 1
        self.evo_history.record(
            epoch=epoch,
            module=module,
            change=(
                f"Snapshot {current_snapshot[:12]} regressed vs baseline on "
                f"{regression.get('shared_tasks')} shared tasks (delta={regression.get('delta'):.2f})"
            ),
            verdict="rolled_back",
            snapshot_id=current_snapshot,
        )
        return rollback_target

    def _run_function_merge(
        self,
        *,
        module: str,
        current_snapshot: str,
        rollout_report: dict[str, Any],
        batch_ids: tuple[str, ...],
        batch_obs: list[RolloutObservation],
        scope_spec: ScopeSpec | None,
        scope_guard: ScopeGuard,
        epoch: int,
    ) -> str:
        if not self.config["enable_function_merge"] or current_snapshot == self.root:
            return current_snapshot
        diff_text, _ = _build_unified_diff(
            _snapshot_files(self.runtime, self.root),
            _snapshot_files(self.runtime, current_snapshot),
        )
        audit_attempt = self._next_attempt(f"{module}-merge-audit")
        audit_parent = str(rollout_report.get("snapshot_id") or current_snapshot)
        _start_control(self.runtime, audit_attempt, parent=audit_parent)
        mod_files = _module_editable_paths(self.runtime, current_snapshot, scope_guard)
        cur_files_raw = _snapshot_files(self.runtime, current_snapshot)
        current_module_files: dict[str, str] = {}
        for path in mod_files:
            raw_bytes = cur_files_raw.get(path)
            if raw_bytes is None:
                continue
            try:
                current_module_files[path] = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                continue
        merge_diag = self._call_role(
            slot="merge_analyzer",
            attempt=audit_attempt,
            call_key=f"{audit_attempt}:merge-analyze",
            parent=current_snapshot,
            report=rollout_report,
            request={
                "module": module,
                "module_files": tuple(mod_files),
                "current_module_files": current_module_files,
                "max_evidence_chars": self.config["max_evidence_chars"],
                "diff_text": diff_text,
                "analyzer_max_attempts": self.config["analyzer_max_attempts"],
            },
        )
        plan = _decode_plan(merge_diag)
        if not plan.get("needs_merge"):
            return current_snapshot

        merge_attempt = self._next_attempt(f"{module}-merge")
        self.runtime.start(merge_attempt, parent=current_snapshot)
        edit_prompt = prompt_templates.FUNCTION_MERGE_EDIT_TEMPLATE.format(
            module=module,
            merge_plan=str(plan.get("merge_plan") or ""),
        )
        edit_diag = DiagnosisReport(
            parent_snapshot_id=current_snapshot,
            summary=edit_prompt,
            plan=json.dumps({"mode": "function_merge", "module": module}, ensure_ascii=False),
        )
        try:
            mut_snap, mut_receipt = self.runtime.edit(
                f"{merge_attempt}:optimize",
                current_snapshot,
                self.runtime.operator_spec("optimize"),
                request=edit_diag,
                origin_parent_id=current_snapshot,
                slot="optimize",
                scope_override=scope_spec,
            )
            mut, _ = _mutation_from_edit(self.runtime, current_snapshot, mut_snap, mut_receipt)
        except BudgetExhausted:
            _finish_failed(self.runtime, merge_attempt, self.runtime.stop_reason() or "budget_exhausted")
            raise
        except FAILURES as exc:
            _finish_failed(self.runtime, merge_attempt, str(exc))
            return current_snapshot
        cand_id = mut.get("snapshot_id")
        if cand_id is None:
            _finish_no_change(self.runtime, merge_attempt, current_snapshot, "Function merge made no changes")
            return current_snapshot
        self.runtime.record_candidate(merge_attempt, current_snapshot, mut, rollout_report)
        gate_res = self._run_validation_gates(
            attempt=merge_attempt,
            parent=current_snapshot,
            mutation=mut,
            module=module,
            intent=f"Function Merge for {module}: {plan.get('merge_plan')}",
            rollout_report=rollout_report,
            batch_ids=batch_ids,
            batch_obs=batch_obs,
            scope_spec=scope_spec,
            scope_guard=scope_guard,
            skip_diff_review=True,
            allow_repair=False,
            seed_offset=int(merge_attempt.split("-")[1]) * 23,
        )
        if not gate_res.get("passed"):
            return current_snapshot
        merged_id = str(gate_res["candidate_id"])
        self.runtime.retain_update(
            str(gate_res["attempt"]),
            str(gate_res["parent_id"]),
            merged_id,
            f"ModularRSI function merge for {module}",
        )
        self._record_retained(merged_id)
        self.evo_history.record(
            epoch=epoch,
            module=module,
            change=f"Function merge: {str(plan.get('merge_plan') or '')[:180]}",
            verdict="promoted",
            snapshot_id=merged_id,
        )
        return merged_id

    def _evolve_single_module(self, mod_index: int, module: str) -> str:
        if self.state.get("module_done", {}).get(module):
            return str(self.state["module_snapshots"].get(module, self.root))

        scope_spec = self.module_scopes.get(module)
        scope_guard = self.module_guards.get(module)
        if scope_guard is None:
            raise ValueError(f"Unknown module scope: {module}")
        current_snap = str(self.state["module_snapshots"].get(module, self.root))
        completed_windows = set(self.state.get("completed_windows") or ())
        windows_by_mod = self.state.setdefault("module_windows_run", {})
        last_batch_by_mod = self.state.setdefault("module_last_batch", {})
        windows_run = int(windows_by_mod.get(module) or 0)
        last_report: dict[str, Any] | None = None
        last_batch_ids: tuple[str, ...] = ()
        last_obs: list[RolloutObservation] = []
        ledger = self._ledger(module)
        memory = self._memory(module)

        for epoch in range(self.config["epochs"]):
            batches = self._batch_schedule(mod_index, epoch)
            for b_idx, batch_ids in enumerate(batches):
                window_key = f"{module}:e{epoch}:b{b_idx}"
                if window_key in completed_windows:
                    continue
                if self.runtime.stop_reason():
                    return current_snap
                remaining = self._remaining_edit_attempts()
                if remaining is not None and remaining <= 0:
                    return current_snap

                roll_attempt = self._next_attempt(f"{module}-e{epoch}-b{b_idx}-roll")
                _start_control(self.runtime, roll_attempt, parent=current_snap)
                observations, rollout_report, eval_ids, resolved_metric, resolved_direction = _collect_k_rolls(
                    self.runtime,
                    key_prefix=f"mod-{module}:e{epoch}:b{b_idx}",
                    snapshot_id=current_snap,
                    batch_ids=batch_ids,
                    k_rollouts=self.config["k_rollouts"],
                    attempt=roll_attempt,
                    metric=self.metric,
                    direction=self.direction,
                    max_trace_chars=self.config["max_trace_chars"],
                )
                self.metric = resolved_metric
                self.direction = resolved_direction
                for eid in eval_ids:
                    self._record_eval_id(eid)
                if current_snap == self.root and not self.state.get("root_train_eval_id") and eval_ids:
                    self.state["root_train_eval_id"] = eval_ids[0]

                _record_task_rewards(
                    self.state["snapshot_rewards"],
                    current_snap,
                    observations,
                    pass_threshold=self.config["pass_threshold"],
                    direction=self.direction,
                )
                rolled_snap = self._maybe_confirm_rollback(module, current_snap, epoch)
                if rolled_snap != current_snap:
                    # Rollback triggered: revert head and skip diagnosing on the rolled-back batch's report.
                    current_snap = rolled_snap
                    self.state["module_snapshots"][module] = current_snap
                    windows_run += 1
                    windows_by_mod[module] = windows_run
                    last_report = rollout_report
                    last_batch_ids = batch_ids
                    last_obs = observations
                    last_batch_by_mod[module] = {
                        "batch_ids": list(batch_ids),
                        "eval_id": str(rollout_report.get("evaluation_id") or ""),
                    }
                    self.state.setdefault("completed_windows", []).append(window_key)
                    completed_windows.add(window_key)
                    self._persist_round()
                    continue

                self.state["module_snapshots"][module] = current_snap
                routed = route_batch(
                    observations,
                    ledger=ledger,
                    memory=memory if self.config["enable_trajectory_memory"] else None,
                    epoch=epoch,
                    pass_threshold=self.config["pass_threshold"],
                    wasteful_episodes=self.config["wasteful_episodes"],
                    wasteful_repeat_ratio=self.config["wasteful_repeat_ratio"],
                    stuck_n=self.config["stuck_n"],
                    cooldown_m=self.config["cooldown_m"],
                    enable_efficiency=self.config["enable_efficiency_analysis"],
                    direction=self.direction,
                )
                if self.config["enable_trajectory_memory"]:
                    memory.record(
                        observations,
                        pass_threshold=self.config["pass_threshold"],
                        direction=self.direction,
                    )

                has_work = bool(routed.contrast_items or routed.efficiency_items)
                if has_work:
                    records = self._run_batch_diagnoses(
                        module=module,
                        step_label=window_key,
                        parent=current_snap,
                        rollout_report=rollout_report,
                        scope_guard=scope_guard,
                        routed=routed,
                    )
                    self._route_and_cluster_findings(
                        module=module,
                        step_label=window_key,
                        parent=current_snap,
                        rollout_report=rollout_report,
                        scope_guard=scope_guard,
                        records=records,
                    )
                if has_work or self.backlog.open_proposals(module):
                    next_snap = self._run_two_lane_window(
                        module=module,
                        epoch=epoch,
                        step_label=window_key,
                        parent=current_snap,
                        rollout_report=rollout_report,
                        batch_ids=batch_ids,
                        batch_obs=observations,
                        scope_spec=scope_spec,
                        scope_guard=scope_guard,
                    )
                    if next_snap != current_snap:
                        current_snap = next_snap
                        self.state["module_snapshots"][module] = current_snap
                        self.state["module_history"].setdefault(module, [self.root]).append(current_snap)

                windows_run += 1
                windows_by_mod[module] = windows_run
                interval = self.config["function_merge_interval"]
                if interval > 0 and windows_run % interval == 0:
                    merged = self._run_function_merge(
                        module=module,
                        current_snapshot=current_snap,
                        rollout_report=rollout_report,
                        batch_ids=batch_ids,
                        batch_obs=observations,
                        scope_spec=scope_spec,
                        scope_guard=scope_guard,
                        epoch=epoch,
                    )
                    if merged != current_snap:
                        current_snap = merged
                        self.state["module_snapshots"][module] = current_snap
                        self.state["module_history"].setdefault(module, [self.root]).append(current_snap)

                last_report = rollout_report
                last_batch_ids = batch_ids
                last_obs = observations
                last_batch_by_mod[module] = {
                    "batch_ids": list(batch_ids),
                    "eval_id": str(rollout_report.get("evaluation_id") or ""),
                }
                self.state.setdefault("completed_windows", []).append(window_key)
                completed_windows.add(window_key)
                self._persist_round()

        if last_report is None:
            saved_last = last_batch_by_mod.get(module)
            if isinstance(saved_last, dict) and saved_last.get("eval_id"):
                try:
                    last_report = self.runtime.evaluation_report(str(saved_last["eval_id"]))
                    last_batch_ids = tuple(saved_last.get("batch_ids") or ())
                except Exception:
                    last_report = None

        merge_at_end = self.config["enable_function_merge"] and self.config["function_merge_interval"] == 0
        if merge_at_end and last_report is not None and not self.runtime.stop_reason():
            merged = self._run_function_merge(
                module=module,
                current_snapshot=current_snap,
                rollout_report=last_report,
                batch_ids=last_batch_ids,
                batch_obs=last_obs,
                scope_spec=scope_spec,
                scope_guard=scope_guard,
                epoch=self.config["epochs"] - 1,
            )
            if merged != current_snap:
                current_snap = merged
                self.state["module_snapshots"][module] = current_snap
                self.state["module_history"].setdefault(module, [self.root]).append(current_snap)

        self.state.setdefault("module_done", {})[module] = True
        self._persist_round()
        return current_snap

    def _compose_evolved_modules(self) -> tuple[str, str]:
        """Deterministically compose independently evolved module snapshots onto root."""
        root_files = _snapshot_files(self.runtime, self.root)
        writes: dict[str, bytes] = {}
        deletes: list[str] = []
        path_owners: dict[str, str] = {}
        conflicts: list[str] = []
        module_diff_blocks: list[str] = []
        changed_modules: list[str] = []

        for mod_name in self.module_globs:
            snap_id = str(self.state["module_snapshots"].get(mod_name, self.root))
            if snap_id == self.root:
                continue
            mod_files = _snapshot_files(self.runtime, snap_id)
            diff_text, changed = _build_unified_diff(root_files, mod_files, max_chars=3000)
            if not changed:
                continue
            changed_modules.append(mod_name)
            module_diff_blocks.append(f"### Module `{mod_name}` (snapshot={snap_id[:12]})\n```diff\n{diff_text}\n```")
            scope_guard = self.module_guards.get(mod_name)
            if scope_guard is None:
                continue
            for path in changed:
                if scope_guard.resolve(path) != "editable":
                    continue
                new_val = mod_files.get(path)
                prior_owner = path_owners.get(path)
                if prior_owner is not None:
                    prior_val = None if path in deletes else writes.get(path)
                    if prior_val != new_val:
                        conflicts.append(
                            f"{path}: conflicting edits from modules {prior_owner!r} and {mod_name!r}; "
                            f"kept {prior_owner!r}"
                        )
                    continue
                path_owners[path] = mod_name
                if new_val is None:
                    if path not in deletes:
                        deletes.append(path)
                else:
                    writes[path] = new_val

        if conflicts:
            self.state["composition_conflicts"] = conflicts

        diffs_summary = "\n\n".join(module_diff_blocks) if module_diff_blocks else "(no module changes)"
        if not writes and not deletes:
            return self.root, diffs_summary
        if len(changed_modules) == 1:
            return str(self.state["module_snapshots"].get(changed_modules[0], self.root)), diffs_summary

        comp_attempt = self._next_attempt("compose")
        self.runtime.start(comp_attempt, parent=self.root)
        comp_diag = _build_rebase_diagnosis(
            self.root,
            writes,
            deletes,
            f"Compose independently evolved modules: {', '.join(changed_modules)}",
        )
        try:
            comp_snap, comp_receipt = self.runtime.edit(
                f"{comp_attempt}:optimize",
                self.root,
                self.runtime.operator_spec("optimize"),
                request=comp_diag,
                origin_parent_id=self.root,
                slot="optimize",
            )
            comp_mut, comp_diff = _mutation_from_edit(self.runtime, self.root, comp_snap, comp_receipt)
        except BudgetExhausted:
            _finish_failed(self.runtime, comp_attempt, self.runtime.stop_reason() or "budget_exhausted")
            raise
        comp_cand = comp_mut.get("snapshot_id")
        if comp_cand is None:
            _finish_no_change(self.runtime, comp_attempt, self.root, "Module composition produced no diff")
            return self.root, diffs_summary

        ref_report: dict[str, Any] | None = None
        saved_root_eval = self.state.get("root_train_eval_id")
        if saved_root_eval:
            try:
                candidate_ref = self.runtime.evaluation_report(str(saved_root_eval))
                if candidate_ref.get("snapshot_id") == self.root:
                    ref_report = candidate_ref
            except Exception:
                ref_report = None
        if ref_report is None:
            seed_batch = tuple(self.train_ids[: min(self.config["batch_size"], len(self.train_ids))])
            try:
                ref_report = self.runtime.evaluate(
                    f"{comp_attempt}:ref-train",
                    self.root,
                    "train",
                    attempt=comp_attempt,
                    task_ids=seed_batch,
                )
            except BudgetExhausted:
                _finish_failed(self.runtime, comp_attempt, self.runtime.stop_reason() or "budget_exhausted")
                raise
            self._record_eval_id(ref_report["evaluation_id"])
            self.state["root_train_eval_id"] = ref_report["evaluation_id"]
        self.runtime.record_candidate(comp_attempt, self.root, comp_mut, ref_report)
        filter_spec = self.runtime.operator_spec("filter")
        if filter_spec is not None:
            decision = self.runtime.compute(
                f"{comp_attempt}:filter",
                filter_spec,
                request=FilterInput(
                    parent=self.runtime.state.view(self.root),
                    candidate=self.runtime.state.view(str(comp_cand)),
                    diff=comp_diff,
                    rollout=ref_report,
                ),
                target_snapshot_id=str(comp_cand),
                slot="filter",
                role="filter",
            )
            if not decision.accepted:
                self.runtime.finish_attempt(
                    comp_attempt,
                    "rejected_filter",
                    f"composition filter failed: {decision.reason}",
                    parent=self.root,
                    candidate=str(comp_cand),
                )
                return self.root, diffs_summary

        self.runtime.retain_update(
            comp_attempt,
            self.root,
            str(comp_cand),
            f"ModularRSI composed modules: {', '.join(changed_modules)}",
        )
        self._record_retained(str(comp_cand))
        return str(comp_cand), diffs_summary

    def _run_cross_module_integration(self) -> str:
        if self.state.get("integration_done") and self.state.get("integrated_snapshot"):
            return str(self.state["integrated_snapshot"])

        composed, module_diffs = self._compose_evolved_modules()
        self.state["integrated_snapshot"] = composed
        if not self.config["enable_cross_module_integration"] or len(self.module_globs) <= 1:
            self.state["integration_done"] = True
            return composed
        if composed == self.root:
            self.state["integration_done"] = True
            return composed

        current_snap = composed
        completed_windows = set(self.state.get("completed_windows") or ())
        for ep in range(self.config["integration_epochs"]):
            batches = self._batch_schedule(99, ep)
            for b_idx, batch_ids in enumerate(batches):
                int_key = f"integration:e{ep}:b{b_idx}"
                if int_key in completed_windows:
                    continue
                if self.runtime.stop_reason():
                    self.state["integrated_snapshot"] = current_snap
                    return current_snap
                remaining = self._remaining_edit_attempts()
                if remaining is not None and remaining <= 0:
                    self.state["integrated_snapshot"] = current_snap
                    return current_snap

                int_roll_att = self._next_attempt(f"integ-e{ep}-b{b_idx}-roll")
                _start_control(self.runtime, int_roll_att, parent=current_snap)
                observations, rollout_report, eval_ids, resolved_metric, resolved_direction = _collect_k_rolls(
                    self.runtime,
                    key_prefix=f"integration:e{ep}:b{b_idx}",
                    snapshot_id=current_snap,
                    batch_ids=batch_ids,
                    k_rollouts=self.config["k_rollouts"],
                    attempt=int_roll_att,
                    metric=self.metric,
                    direction=self.direction,
                    max_trace_chars=self.config["max_trace_chars"],
                )
                self.metric = resolved_metric
                self.direction = resolved_direction
                for eid in eval_ids:
                    self._record_eval_id(eid)

                trajectories_md = "\n\n".join(
                    obs.render_markdown(
                        include_reward=True,
                        max_chars=800,
                        pass_threshold=self.config["pass_threshold"],
                        direction=self.direction,
                    )
                    for obs in observations[:8]
                )
                int_diag = self._call_role(
                    slot="integration_analyzer",
                    attempt=int_roll_att,
                    call_key=f"{int_roll_att}:integration-analyze",
                    parent=current_snap,
                    report=rollout_report,
                    request={
                        "module_diffs": module_diffs,
                        "trajectories": trajectories_md,
                        "analyzer_max_attempts": self.config["analyzer_max_attempts"],
                    },
                )
                plan = _decode_plan(int_diag)
                if not plan.get("has_conflict"):
                    self.state.setdefault("completed_windows", []).append(int_key)
                    completed_windows.add(int_key)
                    self._persist_round()
                    continue

                self._consume_edit_attempt()
                rep_attempt = self._next_attempt(f"integ-e{ep}-b{b_idx}-repair")
                self.runtime.start(rep_attempt, parent=current_snap)
                repair_prompt = prompt_templates.INTEGRATION_REPAIR_TEMPLATE.format(
                    addressed=str(plan.get("addressed") or ""),
                    interaction=str(plan.get("interaction") or ""),
                    repair_plan=str(plan.get("repair_plan") or ""),
                    module_diffs=module_diffs,
                )
                rep_diag = DiagnosisReport(
                    parent_snapshot_id=current_snap,
                    summary=repair_prompt,
                    plan=json.dumps({"mode": "integration_repair"}, ensure_ascii=False),
                )
                try:
                    mut_snap, mut_receipt = self.runtime.edit(
                        f"{rep_attempt}:optimize",
                        current_snap,
                        self.runtime.operator_spec("optimize"),
                        request=rep_diag,
                        origin_parent_id=current_snap,
                        slot="optimize",
                    )
                    mut, _ = _mutation_from_edit(self.runtime, current_snap, mut_snap, mut_receipt)
                except BudgetExhausted:
                    _finish_failed(self.runtime, rep_attempt, self.runtime.stop_reason() or "budget_exhausted")
                    raise
                except FAILURES as exc:
                    _finish_failed(self.runtime, rep_attempt, str(exc))
                    self.state.setdefault("completed_windows", []).append(int_key)
                    completed_windows.add(int_key)
                    self._persist_round()
                    continue
                cand_id = mut.get("snapshot_id")
                if cand_id is None:
                    _finish_no_change(self.runtime, rep_attempt, current_snap, "Integration repair made no edits")
                    self.state.setdefault("completed_windows", []).append(int_key)
                    completed_windows.add(int_key)
                    self._persist_round()
                    continue
                self.runtime.record_candidate(rep_attempt, current_snap, mut, rollout_report)
                gate_res = self._run_validation_gates(
                    attempt=rep_attempt,
                    parent=current_snap,
                    mutation=mut,
                    module="integration",
                    intent=f"Cross-module integration: {plan.get('addressed')}",
                    rollout_report=rollout_report,
                    batch_ids=batch_ids,
                    batch_obs=observations,
                    scope_spec=None,
                    scope_guard=self.full_guard,
                    seed_offset=int(rep_attempt.split("-")[1]) * 29,
                )
                if gate_res.get("passed"):
                    promoted = str(gate_res["candidate_id"])
                    self.runtime.retain_update(
                        str(gate_res["attempt"]),
                        str(gate_res["parent_id"]),
                        promoted,
                        f"ModularRSI integration repair: {plan.get('addressed')}",
                    )
                    self._record_retained(promoted)
                    current_snap = promoted
                    self.state["integrated_snapshot"] = current_snap
                    self.state["promotions"] = int(self.state.get("promotions") or 0) + 1
                self.state.setdefault("completed_windows", []).append(int_key)
                completed_windows.add(int_key)
                self._persist_round()

        self.state["integrated_snapshot"] = current_snap
        self.state["integration_done"] = True
        self._persist_round()
        return current_snap

    def _select_final_version(self, final_candidate: str, reason: str) -> dict[str, Any]:
        versions = list(dict.fromkeys([self.root, *(self.state.get("retained_snapshots") or ())]))
        if not self.config["validate_on_val"]:
            selected = final_candidate if final_candidate in versions else self.root
            self.runtime.promote(selected, key="modular_rsi:promotion")
            return self.runtime.finish_selected(
                reason,
                versions,
                selected,
                modular_rsi_modules=list(self.module_globs),
                modular_rsi_promotions=int(self.state.get("promotions") or 0),
                modular_rsi_rollbacks=int(self.state.get("rollbacks") or 0),
            )

        candidates_to_val = list(
            dict.fromkeys(
                [
                    self.root,
                    *(str(self.state["module_snapshots"].get(m, self.root)) for m in self.module_globs),
                    final_candidate,
                ]
            )
        )
        val_scores: dict[str, float] = dict(self.state.get("val_scores") or {})
        val_eval_ids: dict[str, str] = dict(self.state.get("val_eval_ids") or {})

        metric = self.metric or "score"
        direction = self.direction or "maximize"
        for idx, snap_id in enumerate(candidates_to_val):
            if snap_id in val_eval_ids or self.runtime.stop_reason():
                continue
            try:
                val_report = self.runtime.evaluate(f"modular_rsi:val:{idx}:{snap_id[:12]}", snap_id, "val")
            except BudgetExhausted:
                reason = self.runtime.stop_reason() or "budget_exhausted"
                break
            if val_report.get("complete"):
                val_scores[snap_id] = _primary_score(val_report, metric)
                val_eval_ids[snap_id] = val_report["evaluation_id"]
                self._record_eval_id(val_report["evaluation_id"])

        self.state["val_scores"] = val_scores
        self.state["val_eval_ids"] = val_eval_ids

        best_snap = self.root
        best_score = val_scores.get(self.root, float("-inf") if direction == "maximize" else float("inf"))
        for snap_id in candidates_to_val:
            score = val_scores.get(snap_id)
            if score is None or snap_id == self.root:
                continue
            if _is_better_score(score, best_score, direction) or (
                score == best_score and snap_id == final_candidate
            ):
                best_snap = snap_id
                best_score = score

        selected_eval = val_eval_ids.get(best_snap)
        self.runtime.promote(best_snap, key="modular_rsi:promotion")
        return self.runtime.finish_selected(
            reason,
            versions,
            best_snap,
            selected_evaluation=selected_eval,
            modular_rsi_modules=list(self.module_globs),
            modular_rsi_promotions=int(self.state.get("promotions") or 0),
            modular_rsi_rollbacks=int(self.state.get("rollbacks") or 0),
        )

    def execute(self) -> dict[str, Any]:
        if not self.train_ids:
            raise ValueError("ModularRSI requires a non-empty Train split")
        if self.config["validate_on_val"] and not self.val_ids:
            raise ValueError("ModularRSI requires a non-empty Validation split when validate_on_val is true")

        if self.config["validate_on_val"]:
            baseline = self.runtime.evaluate("baseline", self.root, "val")
            if not baseline.get("complete"):
                return self.runtime.finish_selected(self.runtime.stop_reason() or "baseline_failed", [], None)
            self.baseline_report = baseline
            self.metric, self.direction = _metric_info(self.runtime, baseline)

        self._init_state()
        if self.config["validate_on_val"] and self.baseline_report:
            self._record_eval_id(self.baseline_report["evaluation_id"])
            self.state.setdefault("val_scores", {})[self.root] = _primary_score(
                self.baseline_report,
                self.metric or "score",
            )
            self.state.setdefault("val_eval_ids", {})[self.root] = self.baseline_report["evaluation_id"]

        if getattr(self.runtime, "max_attempts", None) == 0:
            return self._select_final_version(self.root, "evaluation_only")

        reason = "modular_evolution_completed"
        final_candidate = self.root

        try:
            for mod_index, module in enumerate(self.module_globs):
                if self.runtime.stop_reason():
                    reason = self.runtime.stop_reason()
                    break
                remaining = self._remaining_edit_attempts()
                if remaining is not None and remaining <= 0:
                    reason = "attempt_limit"
                    break
                final_candidate = self._evolve_single_module(mod_index, module)
            if reason == "modular_evolution_completed" and not self.runtime.stop_reason():
                remaining = self._remaining_edit_attempts()
                if remaining is not None and remaining <= 0:
                    reason = "attempt_limit"
                elif len(self.module_globs) > 1:
                    final_candidate = self._run_cross_module_integration()
                else:
                    sole_mod = next(iter(self.module_globs))
                    final_candidate = str(self.state["module_snapshots"].get(sole_mod, self.root))
        except BudgetExhausted:
            reason = self.runtime.stop_reason() or "budget_exhausted"

        stop_now = self.runtime.stop_reason()
        if reason == "modular_evolution_completed" and stop_now is not None:
            reason = stop_now
        elif reason == "modular_evolution_completed":
            remaining = self._remaining_edit_attempts()
            all_modules_done = all(self.state.get("module_done", {}).get(m) for m in self.module_globs)
            needs_integration = len(self.module_globs) > 1 and not self.state.get("integration_done")
            has_unfinished_work = (not all_modules_done) or needs_integration
            if remaining is not None and remaining <= 0 and has_unfinished_work:
                reason = "attempt_limit"

        return self._select_final_version(final_candidate, reason)


Orchestrator = ModularRSIOrchestrator
