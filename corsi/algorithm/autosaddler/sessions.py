# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Session helpers and lifecycle utilities for the AutoSaddler orchestrator."""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from corsi.algorithm.autosaddler.evodag import (
    allocate_candidate_id,
    build_history_summary,
    component_source_options,
    compute_diff_summary,
    select_best_candidate,
)
from corsi.contracts.models import DiagnosisReport
from corsi.contracts.validation import InvalidEvaluationResult
from corsi.kernel.batching import FAILURES
from corsi.orchestration.operator.shared.evidence import sanitize_train_report
from corsi.substrate.metering.llm_meter import BudgetExhausted


def metric_info(runtime: Any, config: Mapping[str, Any], sample_report: Mapping[str, Any]) -> tuple[str, str]:
    """Resolve primary metric name and optimization direction from config or report conditions."""
    metric = config.get("primary_metric") or runtime.config.get("primary_metric")
    conditions = sample_report.get("conditions") or {}
    metrics_map = conditions.get("metrics") or {}
    if metric is None:
        metric = next(iter(sorted(metrics_map)), "score")
    meta = metrics_map.get(metric) or {}
    direction = str(meta.get("direction") or "maximize")
    return str(metric), direction


def snapshot_files(runtime: Any, snapshot_id: str) -> dict[str, bytes]:
    """Read visible snapshot file bytes through the runtime ScopeView."""
    view = runtime.view(snapshot_id)
    out: dict[str, bytes] = {}
    for path, entry in (getattr(view, "files", None) or {}).items():
        raw = entry.content if hasattr(entry, "content") else entry
        if isinstance(raw, bytes):
            out[path] = raw
    return out


def editable_paths(runtime: Any, snapshot_id: str) -> list[str]:
    """Return sorted paths marked editable under the active Scope."""
    files = snapshot_files(runtime, snapshot_id)
    return sorted(path for path in files if runtime.file_access(path) == "editable")


def all_state_snapshots(state: Mapping[str, Any]) -> list[str]:
    """Collect deduplicated snapshot IDs referenced by EvoDAG state for round checkpoints."""
    snaps: list[str] = []
    seed_snap = state.get("seed_snapshot_id")
    if isinstance(seed_snap, str) and seed_snap:
        snaps.append(seed_snap)
    candidates = state.get("candidates") or {}
    for cid in sorted(candidates):
        node = candidates.get(cid)
        if isinstance(node, Mapping):
            snap = node.get("snapshot_id")
            if isinstance(snap, str) and snap:
                snaps.append(snap)
    return list(dict.fromkeys(snaps))


def record_eval_usage(state: dict[str, Any], eval_id: str, report: Mapping[str, Any], fallback_count: int) -> None:
    """Track unique evaluation IDs and approximate rollout count for BudgetPolicy."""
    eval_ids = state.setdefault("eval_ids", [])
    if eval_id not in eval_ids:
        eval_ids.append(eval_id)
        items = report.get("items")
        count = len(items) if isinstance(items, Sequence) else fallback_count
        state["attempted_rollouts"] = int(state.get("attempted_rollouts", 0)) + max(0, count)


def decode_json_dict(raw: Any) -> dict[str, Any]:
    """Safely decode a JSON object string or dict payload."""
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


def finish_no_change(
    runtime: Any,
    attempt: str,
    parent: str,
    reason: str,
    *,
    parent_train_evaluation: str | None = None,
    fallback_val_eval_id: str | None = None,
    control: bool = False,
) -> None:
    """Close an unchanged attempt using Validation, formal Train, or clean failure fallback.

    Always records a terminal event so neither main nor control attempts remain orphaned.
    """
    del control
    if runtime.terminal(attempt) is not None:
        return

    # 1. Prefer existing Validation report for parent.
    try:
        runtime.validation_report(parent)
    except InvalidEvaluationResult:
        pass
    else:
        runtime.finish_attempt(attempt, "no_change", reason, parent=parent)
        return

    # 2. Use kernel-native parent_train_evaluation when a formal Train report exists for parent.
    if parent_train_evaluation:
        try:
            runtime.finish_attempt(
                attempt,
                "no_change",
                reason,
                parent=parent,
                parent_train_evaluation=parent_train_evaluation,
            )
        except (InvalidEvaluationResult, TypeError):
            pass
        else:
            return

    # 3. For an unvalidated composed parent under full_on_accept, obtain its Validation report.
    if fallback_val_eval_id and not runtime.stop_reason():
        try:
            val_report = runtime.evaluate(fallback_val_eval_id, parent, "val")
        except (BudgetExhausted, *FAILURES):
            val_report = None
        if isinstance(val_report, Mapping) and val_report.get("complete"):
            try:
                runtime.finish_attempt(attempt, "no_change", reason, parent=parent)
                return
            except InvalidEvaluationResult:
                pass

    # 4. Last-resort terminal record (never leave an orphaned attempt or candidate-less rejected_filter).
    runtime.fail(attempt, f"no_change: {reason}")


def _resolve_reflect_anchor(
    runtime: Any,
    state: Mapping[str, Any],
    item: Mapping[str, Any],
    *,
    child_snap: str,
    after_report: Mapping[str, Any],
    before_report: Mapping[str, Any],
) -> tuple[str, Mapping[str, Any], str | None]:
    """Pick an anchor (snapshot_id, train_report, train_eval_id) that has a Validation report if available."""
    train_after_id = str(item.get("train_after_eval_id") or "")
    train_before_id = str(item.get("train_before_eval_id") or "")
    parent_cid = str(item.get("parent_cid") or "C0")
    selected_parent_cid = str(item.get("selected_parent_cid") or parent_cid)
    candidates = state.get("candidates") or {}

    # Candidate anchor order: child -> working parent -> selected accepted parent -> seed C0.
    probes: list[tuple[str, Mapping[str, Any] | None, str | None]] = [
        (child_snap, after_report, train_after_id or None),
    ]
    parent_node = candidates.get(parent_cid)
    if isinstance(parent_node, Mapping):
        p_snap = str(parent_node.get("snapshot_id") or "")
        if p_snap and before_report.get("snapshot_id") == p_snap:
            probes.append((p_snap, before_report, train_before_id or None))

    for cid in (selected_parent_cid, "C0"):
        node = candidates.get(cid)
        if not isinstance(node, Mapping):
            continue
        snap = str(node.get("snapshot_id") or "")
        eval_id = str(node.get("train_eval_id") or "")
        if cid == "C0" and not eval_id:
            eval_id = str(state.get("seed_train_eval_id") or "")
        if snap and eval_id:
            try:
                rep = runtime.evaluation_report(eval_id)
            except InvalidEvaluationResult:
                continue
            if rep.get("snapshot_id") == snap:
                probes.append((snap, rep, eval_id))

    for snap, rep, eval_id in probes:
        if not snap or rep is None:
            continue
        try:
            runtime.validation_report(snap)
            return snap, rep, eval_id
        except InvalidEvaluationResult:
            continue

    return child_snap, after_report, train_after_id or None


def drain_pending_reflections(
    runtime: Any,
    config: Mapping[str, Any],
    state: dict[str, Any],
    *,
    metric: str,
) -> None:
    """Execute scheduled deferred reflection sessions and append extracted lessons into EvoDAG."""
    pending = list(state.get("pending_reflections") or ())
    if not pending:
        return

    remaining: list[dict[str, Any]] = []
    for idx, item in enumerate(pending):
        if runtime.stop_reason():
            remaining.extend(pending[idx:])
            break
        owning_iter = int(item.get("owning_iteration", 0))
        child_cid = str(item.get("child_cid") or "")
        parent_cid = str(item.get("parent_cid") or "C0")
        child_snap = str(item.get("child_snapshot_id") or "")
        train_before_id = str(item.get("train_before_eval_id") or "")
        train_after_id = str(item.get("train_after_eval_id") or "")
        if not child_snap or not train_after_id:
            continue

        reflect_attempt = f"attempt-{owning_iter}-reflect"
        try:
            after_report = runtime.evaluation_report(train_after_id)
            before_report = runtime.evaluation_report(train_before_id) if train_before_id else {"items": []}
        except InvalidEvaluationResult:
            continue

        anchor_snap, anchor_report, anchor_train_id = _resolve_reflect_anchor(
            runtime,
            state,
            item,
            child_snap=child_snap,
            after_report=after_report,
            before_report=before_report,
        )

        if not runtime.started(reflect_attempt):
            try:
                runtime.start(reflect_attempt, parent=anchor_snap, control=True, round_number=owning_iter)
            except TypeError:
                runtime.start(reflect_attempt, parent=anchor_snap)

        safe_before = sanitize_train_report(before_report)
        safe_after = sanitize_train_report(after_report)
        history_summary = build_history_summary(
            state,
            list(item.get("train_case_ids") or ()),
            max_chars=max(2000, int(config.get("max_evidence_chars", 24000)) // 2),
            max_diff_chars=int(config.get("max_diff_chars", 4000)),
        )
        reflect_ctx = replace(
            runtime.context(reflect_attempt, baseline=anchor_report),
            inputs={
                "autosaddler_mode": "reflect",
                "session_retries": int(config.get("session_retries", 2)),
                "max_evidence_chars": int(config.get("max_evidence_chars", 24000)),
                "max_trace_chars": int(config.get("max_trace_chars", 3000)),
                "primary_metric": metric,
                "iteration": owning_iter,
                "patch_phase": str(item.get("patch_phase") or "capability"),
                "parent_cid": parent_cid,
                "child_cid": child_cid,
                "train_case_ids": list(item.get("train_case_ids") or ()),
                "before_score": float(item.get("before_score", 0.0)),
                "after_score": float(item.get("after_score", 0.0)),
                "accepted": bool(item.get("accepted", False)),
                "acceptance_reason": str(item.get("acceptance_reason") or ""),
                "case_outcomes": dict(item.get("case_outcomes") or {}),
                "parent_dev_score": item.get("parent_dev_score"),
                "child_dev_score": item.get("child_dev_score"),
                "diagnosis": str(item.get("diagnosis") or ""),
                "intent": str(item.get("intent") or ""),
                "changed_units": list(item.get("changed_units") or ()),
                "diff_text": str(item.get("diff_text") or ""),
                "before_rollout": safe_before,
                "after_rollout": safe_after,
                "history_summary": history_summary,
            },
        )
        try:
            diag = runtime.call(
                runtime.operators.diagnose,
                key=f"{reflect_attempt}:reflect",
                stage_input=dict(
                    attempt=reflect_attempt,
                    parent=anchor_snap,
                    report=anchor_report,
                    ctx=reflect_ctx,
                ),
            )
        except BudgetExhausted:
            if runtime.terminal(reflect_attempt) is None:
                runtime.fail(reflect_attempt, runtime.stop_reason() or "budget_exhausted")
            remaining.extend(pending[idx:])
            break
        except FAILURES as exc:
            # Mirrors AutoSaddler V2: exhausted reflection retries abandon only that deferred reflection.
            if runtime.terminal(reflect_attempt) is None:
                runtime.fail(reflect_attempt, f"reflection abandoned: {exc}")
            continue

        parsed = decode_json_dict(getattr(diag, "plan", None))
        lessons = parsed.get("lessons") if isinstance(parsed.get("lessons"), list) else []
        state.setdefault("lessons", []).append(
            {
                "candidate_id": child_cid,
                "owning_iteration": owning_iter,
                "lessons": lessons,
            }
        )
        if runtime.terminal(reflect_attempt) is None:
            finish_no_change(
                runtime,
                reflect_attempt,
                anchor_snap,
                f"reflection recorded ({len(lessons)} lesson(s))",
                parent_train_evaluation=anchor_train_id,
                control=True,
            )

    state["pending_reflections"] = remaining


def run_evolution_selection(
    runtime: Any,
    config: Mapping[str, Any],
    state: dict[str, Any],
    *,
    iteration: int,
    patch_phase: str,
    batch_case_ids: Sequence[str],
    direction: str,
) -> tuple[list[str], dict[str, str], str]:
    """Run AutoSaddler Evolution Session to select base parent and optional whole-file composition."""
    accepted_ids = list(state.get("accepted_candidate_ids") or ("C0",))
    if len(accepted_ids) == 1 and bool(config.get("skip_evolve_when_single_parent", True)):
        return [accepted_ids[0]], {}, "Single accepted candidate available; continuing from base seed."

    # Anchor the Diagnose call on an accepted candidate that has an archived Train report
    # (preferring one that also has a Validation report so finish_no_change closes cleanly).
    candidates = state.get("candidates") or {}
    anchor_cid: str | None = None
    anchor_eval_id: str | None = None
    fallback_anchor: tuple[str, str] | None = None
    for cid in reversed(accepted_ids):
        node = candidates.get(cid)
        if not isinstance(node, Mapping):
            continue
        eval_id = str(node.get("train_eval_id") or "")
        if cid == "C0" and not eval_id:
            eval_id = str(state.get("seed_train_eval_id") or "")
        if not eval_id:
            continue
        snap = str(node.get("snapshot_id") or "")
        if fallback_anchor is None:
            fallback_anchor = (cid, eval_id)
        try:
            runtime.validation_report(snap)
            anchor_cid = cid
            anchor_eval_id = eval_id
            break
        except InvalidEvaluationResult:
            continue

    if anchor_cid is None and fallback_anchor is not None:
        anchor_cid, anchor_eval_id = fallback_anchor

    if anchor_cid is None or anchor_eval_id is None:
        best = select_best_candidate(state, direction=direction)
        best_cid = str(best.get("candidate_id") or accepted_ids[0])
        return [best_cid], {}, "No prior training evaluation yet; starting from initial seed."

    anchor_node = candidates.get(anchor_cid) or {}
    anchor_snap = str(anchor_node.get("snapshot_id") or state.get("seed_snapshot_id"))
    anchor_report = runtime.evaluation_report(anchor_eval_id)

    evolve_attempt = f"attempt-{iteration}-evolve"
    if not runtime.started(evolve_attempt):
        try:
            runtime.start(evolve_attempt, parent=anchor_snap, control=True, round_number=iteration)
        except TypeError:
            runtime.start(evolve_attempt, parent=anchor_snap)

    comp_options = component_source_options(state) if bool(config.get("enable_composition", True)) else {}
    history_summary = build_history_summary(
        state,
        batch_case_ids,
        max_chars=max(2000, int(config.get("max_evidence_chars", 24000)) // 2),
        max_diff_chars=int(config.get("max_diff_chars", 4000)),
    )
    evolve_ctx = replace(
        runtime.context(evolve_attempt, baseline=anchor_report),
        inputs={
            "autosaddler_mode": "evolve",
            "session_retries": int(config.get("session_retries", 2)),
            "iteration": iteration,
            "patch_phase": patch_phase,
            "accepted_candidate_ids": accepted_ids,
            "component_source_options": comp_options,
            "enable_composition": bool(config.get("enable_composition", True)),
            "train_case_ids": list(batch_case_ids),
            "history_summary": history_summary,
        },
    )
    try:
        diag = runtime.call(
            runtime.operators.diagnose,
            key=f"{evolve_attempt}:evolve",
            stage_input=dict(
                attempt=evolve_attempt,
                parent=anchor_snap,
                report=anchor_report,
                ctx=evolve_ctx,
            ),
        )
    except BudgetExhausted:
        if runtime.terminal(evolve_attempt) is None:
            runtime.fail(evolve_attempt, runtime.stop_reason() or "budget_exhausted")
        raise
    except FAILURES as exc:
        if runtime.terminal(evolve_attempt) is None:
            runtime.fail(evolve_attempt, f"evolution selection failed: {exc}")
        raise

    parsed = decode_json_dict(getattr(diag, "plan", None))
    parent_ids = list(parsed.get("parent_ids") or [accepted_ids[0]])
    component_sources = dict(parsed.get("component_sources") or {})
    rationale = str(parsed.get("rationale") or "Selected accepted parent from EvoDAG.")
    if runtime.terminal(evolve_attempt) is None:
        finish_no_change(
            runtime,
            evolve_attempt,
            anchor_snap,
            f"selected {parent_ids}",
            parent_train_evaluation=anchor_eval_id,
            control=True,
        )
    return parent_ids, component_sources, rationale


def compose_working_parent(
    runtime: Any,
    state: dict[str, Any],
    *,
    iteration: int,
    parent_ids: Sequence[str],
    component_sources: Mapping[str, str],
    rationale: str,
    max_diff_chars: int,
) -> tuple[str, str]:
    """Deterministically compose whole-file units from non-base accepted parents onto base parent."""
    candidates = state.get("candidates") or {}
    base_cid = str(parent_ids[0])
    base_node = candidates.get(base_cid) or {}
    base_snap = str(base_node.get("snapshot_id") or state.get("seed_snapshot_id"))

    if len(parent_ids) <= 1 or not component_sources:
        return base_cid, base_snap

    base_files = snapshot_files(runtime, base_snap)
    writes: dict[str, str] = {}
    deletes: list[str] = []
    donor_attempts: list[str] = []
    for unit_path, source_cid in sorted(component_sources.items()):
        if source_cid == base_cid:
            continue
        if runtime.file_access(unit_path) != "editable":
            continue
        donor_node = candidates.get(source_cid)
        if not isinstance(donor_node, Mapping):
            continue
        donor_snap = str(donor_node.get("snapshot_id") or "")
        if not donor_snap:
            continue
        donor_files = snapshot_files(runtime, donor_snap)
        if unit_path in donor_files:
            if donor_files.get(unit_path) != base_files.get(unit_path):
                writes[unit_path] = base64.b64encode(donor_files[unit_path]).decode("ascii")
        elif unit_path in base_files:
            deletes.append(unit_path)
        donor_att = donor_node.get("attempt_id")
        if isinstance(donor_att, str) and donor_att and donor_att not in donor_attempts:
            if runtime.started(donor_att):
                donor_attempts.append(donor_att)

    if not writes and not deletes:
        return base_cid, base_snap

    base_eval_id = str(base_node.get("train_eval_id") or "")
    if not base_eval_id:
        for cid in reversed(state.get("accepted_candidate_ids") or ()):
            node = candidates.get(cid)
            if isinstance(node, Mapping) and node.get("train_eval_id"):
                base_eval_id = str(node.get("train_eval_id"))
                break
    if not base_eval_id:
        base_eval_id = str(state.get("seed_train_eval_id") or "")
    base_report = runtime.evaluation_report(base_eval_id) if base_eval_id else {"items": []}

    compose_attempt = f"attempt-{iteration}-compose"
    if not runtime.started(compose_attempt):
        try:
            runtime.start(compose_attempt, parent=base_snap, control=True, round_number=iteration)
        except TypeError:
            runtime.start(compose_attempt, parent=base_snap)

    compose_plan = {
        "mode": "compose",
        "parent_ids": list(parent_ids),
        "component_sources": dict(component_sources),
        "writes": writes,
        "deletes": deletes,
    }
    compose_diag = DiagnosisReport(
        parent_snapshot_id=base_snap,
        summary=f"Deterministic AutoSaddler whole-file composition: {dict(component_sources)}",
        findings=(),
        plan=json.dumps(compose_plan, ensure_ascii=False),
    )
    compose_ctx = runtime.context(compose_attempt, baseline=base_report if base_eval_id else None)
    try:
        mutation = runtime.call(
            runtime.operators.optimize,
            key=f"{compose_attempt}:optimize",
            stage_input=dict(
                attempt=compose_attempt,
                parent=base_snap,
                diagnosis=compose_diag,
                history=(),
                ctx=compose_ctx,
            ),
        )
    except FAILURES as exc:
        if runtime.terminal(compose_attempt) is None:
            runtime.fail(compose_attempt, f"composition optimize failed: {exc}")
        return base_cid, base_snap

    composed_snap = mutation.get("snapshot_id")
    if not composed_snap:
        finish_no_change(
            runtime,
            compose_attempt,
            base_snap,
            "composition produced no diff",
            parent_train_evaluation=base_eval_id or None,
            control=True,
        )
        return base_cid, base_snap

    runtime.record_candidate(
        compose_attempt,
        base_snap,
        mutation,
        base_report,
        additional_sources=tuple(donor_attempts),
    )
    try:
        guard = runtime.call(
            runtime.operators.filter,
            key=f"{compose_attempt}:filter",
            stage_input=dict(
                attempt=compose_attempt,
                parent=base_snap,
                mutation=mutation,
                report=base_report,
                history=(),
                ctx=compose_ctx,
            ),
        )
    except FAILURES as exc:
        if runtime.terminal(compose_attempt) is None:
            runtime.fail(compose_attempt, f"composition filter failed: {exc}")
        return base_cid, base_snap

    if not guard.accepted:
        if runtime.terminal(compose_attempt) is None:
            runtime.finish_attempt(
                compose_attempt,
                "rejected_filter",
                f"composition rejected by filter: {guard.reason}",
                parent=base_snap,
                candidate=composed_snap,
            )
        return base_cid, base_snap

    if runtime.terminal(compose_attempt) is None:
        runtime.retain_update(
            compose_attempt,
            base_snap,
            composed_snap,
            f"AutoSaddler iter {iteration} multi-parent composition from {list(parent_ids)}",
        )
    composed_files = snapshot_files(runtime, composed_snap)
    changed_units, diff_text, added, removed = compute_diff_summary(
        base_files,
        composed_files,
        max_diff_chars=max_diff_chars,
    )
    composed_cid = allocate_candidate_id(state)
    state.setdefault("candidates", {})[composed_cid] = {
        "candidate_id": composed_cid,
        "snapshot_id": composed_snap,
        "attempt_id": compose_attempt,
        "parent_ids": list(parent_ids),
        "created_iteration": iteration,
        "kind": "composition",
        "status": "composed",
        "changed_units": list(changed_units),
        "diff_text": diff_text,
        "added_lines": added,
        "removed_lines": removed,
        "patch_phase": None,
        "intent": f"Composed {dict(component_sources)} onto {base_cid}: {rationale}",
        "diagnosis": rationale,
        "expected_effect": "Combine complementary accepted improvements across EvoDAG lineages.",
        "patch_category": "composition",
        "patch_subtype": "whole_file_composition",
        "train_before_score": None,
        "train_after_score": None,
        "train_eval_id": None,
        "dev_score": None,
        "dev_eval_id": None,
    }
    return composed_cid, composed_snap


def finalize_selection(
    runtime: Any,
    config: Mapping[str, Any],
    state: dict[str, Any],
    *,
    reason: str,
    metric: str,
    direction: str,
) -> dict[str, Any]:
    """Select the best accepted candidate and publish final run result.

    Under ``development_policy == "never"``, delivers the latest accepted candidate directly
    without running any Validation evaluation or falling back to C0.
    """
    del metric
    dev_policy = str(config.get("development_policy") or "full_on_accept")
    winner = select_best_candidate(state, direction=direction)
    winner_cid = str(winner.get("candidate_id") or "C0")
    winner_snap = str(winner.get("snapshot_id") or state.get("seed_snapshot_id"))
    winner_eval_id = winner.get("dev_eval_id")

    if dev_policy != "never" and not winner_eval_id:
        winner_cid = "C0"
        winner_snap = str(state.get("seed_snapshot_id"))
        seed_node = (state.get("candidates") or {}).get("C0") or {}
        winner_eval_id = seed_node.get("dev_eval_id")
        winner = seed_node

    accepted_snaps: list[str] = []
    candidates = state.get("candidates") or {}
    for cid in state.get("accepted_candidate_ids") or ():
        node = candidates.get(cid)
        if isinstance(node, Mapping) and node.get("snapshot_id"):
            accepted_snaps.append(str(node.get("snapshot_id")))
    versions = list(dict.fromkeys([str(state.get("seed_snapshot_id")), *accepted_snaps]))

    return runtime.finish_selected(
        reason,
        versions,
        winner_snap,
        selected_evaluation=str(winner_eval_id) if (dev_policy != "never" and winner_eval_id) else None,
        autosaddler_selected_candidate=winner_cid,
        autosaddler_development_score=winner.get("dev_score") if isinstance(winner, Mapping) else None,
        autosaddler_completed_iterations=int(state.get("completed_iterations", 0)),
        autosaddler_accepted_candidates=len(state.get("accepted_candidate_ids") or ()),
        autosaddler_total_candidates=len(candidates),
        autosaddler_lessons_recorded=sum(
            len(rec.get("lessons") or ()) for rec in (state.get("lessons") or ()) if isinstance(rec, Mapping)
        ),
        autosaddler_attempted_rollouts=int(state.get("attempted_rollouts", 0)),
    )
