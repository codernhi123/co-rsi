# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Managed session execution, concurrent dispatch, validation retry, and attempt lifecycle for Harness^2."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from concurrent.futures import CancelledError
from typing import Any

from corsi.algorithm.harness2.library_store import (
    assign_anonymous_ids,
    extract_label_free_rollout,
    extract_rollout_telemetry_score,
    has_valid_experience,
    record_eval_id,
)
from corsi.algorithm.harness2.surface import (
    build_unified_diff,
    decode_text_files,
    diff_summary,
    find_grader_verdict_violation,
    validate_candidate_tree,
)
from corsi.contracts.models import DiagnoseInput, FilterInput
from corsi.contracts.validation import InvalidEvaluationResult
from corsi.kernel.batching import FAILURES
from corsi.kernel.dispatch.worker import encode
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


def is_strictly_better(candidate_score: float, incumbent_score: float | None, direction: str) -> bool:
    if incumbent_score is None:
        return True
    if direction == "minimize":
        return candidate_score < incumbent_score
    return candidate_score > incumbent_score


def snapshot_raw_files(runtime: Any, snapshot_id: str) -> dict[str, bytes]:
    """Read visible file bytes for a snapshot through runtime ScopeView."""
    view = runtime.view(snapshot_id)
    out: dict[str, bytes] = {}
    for path, entry in (getattr(view, "files", None) or {}).items():
        raw = entry.content if hasattr(entry, "content") else entry
        if isinstance(raw, bytes):
            out[path] = raw
    return out


def snapshot_text_files(runtime: Any, snapshot_id: str) -> dict[str, str]:
    return decode_text_files(snapshot_raw_files(runtime, snapshot_id))


def editable_paths(runtime: Any, snapshot_id: str) -> list[str]:
    files = snapshot_raw_files(runtime, snapshot_id)
    return sorted(path for path in files if runtime.file_access(path) == "editable")


def editable_scope_patterns(runtime: Any) -> list[str]:
    """Return configured Scope editable glob rules so prompts allow creating new files."""
    spec = getattr(runtime, "scope_spec", None)
    globs = getattr(spec, "editable_globs", None) or ()
    return [str(pattern) for pattern in globs if isinstance(pattern, str) and pattern.strip()]


def readonly_scope_patterns(runtime: Any) -> list[str]:
    """Return configured Scope readonly glob rules to prevent autotriggering readonly files."""
    spec = getattr(runtime, "scope_spec", None)
    globs = getattr(spec, "readonly_globs", None) or ()
    return [str(pattern) for pattern in globs if isinstance(pattern, str) and pattern.strip()]


def no_access_scope_patterns(runtime: Any) -> list[str]:
    """Return configured Scope no_access glob rules to enforce S-03 precedence."""
    spec = getattr(runtime, "scope_spec", None)
    globs = getattr(spec, "no_access_globs", None) or ()
    return [str(pattern) for pattern in globs if isinstance(pattern, str) and pattern.strip()]


def _has_validation_report(runtime: Any, snapshot_id: str) -> bool:
    try:
        runtime.validation_report(snapshot_id)
    except (InvalidEvaluationResult, AttributeError):
        return False
    return True


def decode_json_dict(raw: Any) -> dict[str, Any]:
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
    stage: str = "diagnose",
) -> None:
    """Close an unchanged or control attempt with valid evidence and zero orphaned attempts."""
    if runtime.terminal(attempt) is not None:
        return

    if _has_validation_report(runtime, parent):
        runtime.finish_attempt(attempt, "no_change", reason, parent=parent)
        return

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

    try:
        runtime.finish_attempt(attempt, "no_change", reason, parent=parent, require_parent_evaluation=False)
    except (InvalidEvaluationResult, TypeError):
        runtime.fail(attempt, f"no_change: {reason}", stage=stage)


def _drain_pending(runtime: Any, pending: set[Any]) -> None:
    """Cancel and drain remaining in-flight async handles without swallowing ExecutionUncertain."""
    for handle in list(pending):
        runtime.cancel(handle)
    first_error: BaseException | None = None
    while pending:
        handle = runtime.wait_any(pending)
        pending.discard(handle)
        try:
            handle.result()
        except (CancelledError, BudgetExhausted):
            pass
        except BaseException as exc:
            if first_error is None:
                first_error = exc
    if first_error is not None:
        raise first_error


def _make_failed_rollout(label: str, eval_key: str, snapshot_id: str, task_id: str, error: str) -> dict[str, Any]:
    del eval_key
    return {
        "label": label,
        "eval_id": None,
        "snapshot_id": snapshot_id,
        "report": None,
        "complete": False,
        "view": {
            "label": label,
            "task_id": task_id,
            "task_prompt": "",
            "deliverable": "",
            "trace": "(rollout failed before producing trajectory)",
            "error": error[:400],
            "delivered": False,
            "ok": False,
        },
        "telemetry_score": None,
    }


def _wrap_rollout(
    label: str,
    eval_key: str,
    snapshot_id: str,
    report: Mapping[str, Any],
    *,
    task_id: str,
    task_public_input: Any,
    config: Mapping[str, Any],
    metric: str,
) -> dict[str, Any]:
    view = extract_label_free_rollout(
        report,
        label=label,
        task_id=task_id,
        task_public_input=task_public_input,
        max_trace_chars=int(config.get("max_trace_chars", 4000)),
        max_deliverable_chars=int(config.get("max_deliverable_chars", 4000)),
    )
    return {
        "label": label,
        "eval_id": str(report.get("evaluation_id") or eval_key),
        "snapshot_id": snapshot_id,
        "report": dict(report),
        "complete": bool(report.get("complete", False)),
        "view": view,
        "telemetry_score": extract_rollout_telemetry_score(report, metric),
    }


def run_rollout_batch(
    runtime: Any,
    items: Sequence[dict[str, Any]],
    *,
    task_id: str,
    task_public_input: Any,
    config: Mapping[str, Any],
    state: dict[str, Any],
    metric: str,
    workers: int,
) -> dict[str, dict[str, Any]]:
    """Run single-task Train rollouts serially or concurrently, returning records in caller order."""
    del state
    if not items:
        return {}
    width = max(1, min(int(workers), len(items)))
    raw_results: dict[str, dict[str, Any]] = {}

    if width == 1:
        for item in items:
            label = str(item.get("label") or "")
            eval_key = str(item.get("eval_key") or "")
            snap_id = str(item.get("snapshot_id") or "")
            att_id = item.get("attempt_id")
            try:
                report = runtime.evaluate(eval_key, snap_id, "train", att_id, (task_id,))
            except FAILURES as exc:
                raw_results[label] = _make_failed_rollout(label, eval_key, snap_id, task_id, str(exc))
                continue
            raw_results[label] = _wrap_rollout(
                label,
                eval_key,
                snap_id,
                report,
                task_id=task_id,
                task_public_input=task_public_input,
                config=config,
                metric=metric,
            )
        return {str(item.get("label") or ""): raw_results.get(str(item.get("label") or ""), {}) for item in items}

    pending: set[Any] = set()
    handle_to_item: dict[Any, dict[str, Any]] = {}
    queue = list(items)
    fallback_items: list[dict[str, Any]] = []
    try:
        while queue or pending:
            while queue and len(pending) < width:
                item = queue.pop(0)
                eval_key = str(item.get("eval_key") or "")
                snap_id = str(item.get("snapshot_id") or "")
                att_id = item.get("attempt_id")
                handle = runtime.submit_evaluation(eval_key, snap_id, "train", att_id, (task_id,))
                pending.add(handle)
                handle_to_item[handle] = item
            if not pending:
                break
            done = runtime.wait_any(pending)
            pending.discard(done)
            item = handle_to_item.pop(done)
            label = str(item.get("label") or "")
            eval_key = str(item.get("eval_key") or "")
            snap_id = str(item.get("snapshot_id") or "")
            try:
                outcome = done.result()
            except ValueError as exc:
                if "managed cooperative runner" in str(exc):
                    fallback_items.append(item)
                    fallback_items.extend(handle_to_item.values())
                    fallback_items.extend(queue)
                    _drain_pending(runtime, pending)
                    break
                raise
            if outcome.failed:
                raw_results[label] = _make_failed_rollout(
                    label, eval_key, snap_id, task_id, str(outcome.error or "rollout failed")
                )
            else:
                raw_results[label] = _wrap_rollout(
                    label,
                    eval_key,
                    snap_id,
                    outcome.value,
                    task_id=task_id,
                    task_public_input=task_public_input,
                    config=config,
                    metric=metric,
                )
    except BaseException:
        _drain_pending(runtime, pending)
        raise

    for item in fallback_items:
        label = str(item.get("label") or "")
        if label in raw_results:
            continue
        eval_key = str(item.get("eval_key") or "")
        snap_id = str(item.get("snapshot_id") or "")
        att_id = item.get("attempt_id")
        try:
            report = runtime.evaluate(eval_key, snap_id, "train", att_id, (task_id,))
        except FAILURES as exc:
            raw_results[label] = _make_failed_rollout(label, eval_key, snap_id, task_id, str(exc))
            continue
        raw_results[label] = _wrap_rollout(
            label,
            eval_key,
            snap_id,
            report,
            task_id=task_id,
            task_public_input=task_public_input,
            config=config,
            metric=metric,
        )

    return {str(item.get("label") or ""): raw_results.get(str(item.get("label") or ""), {}) for item in items}


def _close_started_attempts(
    runtime: Any,
    started_entries: Sequence[tuple[str, str]],
    reason: str,
    *,
    parent_train_evaluation: str | None,
) -> None:
    for att, parent_snap in started_entries:
        if runtime.terminal(att) is None:
            finish_no_change(runtime, att, parent_snap, reason, parent_train_evaluation=parent_train_evaluation)


def _build_stage_request(
    session_payload: Mapping[str, Any],
    *,
    parent_view: Any,
    rollout: Mapping[str, Any],
) -> tuple[str, Any]:
    mode = str(session_payload.get("mode") or "propose").strip().lower()
    if mode == "compose":
        return (
            "composer",
            {
                "parent": parent_view,
                "rollout": rollout,
                "recursion_mode": str(session_payload.get("recursion_mode") or "parallel"),
                "k": int(session_payload.get("k", 1)),
                "index": int(session_payload.get("index", 1)),
                "round_t": session_payload.get("round_t"),
                "task_id": str(session_payload.get("task_id") or ""),
                "task_prompt": str(session_payload.get("task_prompt") or ""),
                "domain_word": str(session_payload.get("domain_word") or "domain"),
                "work_description": str(session_payload.get("work_description") or ""),
                "has_library": bool(session_payload.get("has_library", False)),
                "library_context": str(session_payload.get("library_context") or ""),
                "harness_files": dict(session_payload.get("harness_files") or {}),
                "editable_paths": tuple(session_payload.get("editable_paths") or ()),
                "editable_patterns": tuple(session_payload.get("editable_patterns") or ()),
                "base_rollouts": tuple(dict(r) for r in (session_payload.get("base_rollouts") or ())),
                "pool": tuple(dict(p) for p in (session_payload.get("pool") or ())),
                "checkpoint_snapshots": tuple(dict(c) for c in (session_payload.get("checkpoint_snapshots") or ())),
                "max_evidence_chars": session_payload.get("max_evidence_chars"),
                "max_trace_chars": int(session_payload.get("max_trace_chars", 4000)),
                "max_deliverable_chars": int(session_payload.get("max_deliverable_chars", 4000)),
                "forbid_grader_verdicts": bool(session_payload.get("forbid_grader_verdicts", True)),
                "forbid_template_braces": bool(session_payload.get("forbid_template_braces", False)),
                "retry_error": str(session_payload.get("retry_error") or ""),
                "call_tag": str(session_payload.get("call_tag") or ""),
                "parent_snapshot_id": str(session_payload.get("parent_snapshot_id") or ""),
            },
        )
    if mode == "consolidate":
        return (
            "consolidator",
            {
                "parent": parent_view,
                "rollout": rollout,
                "domain_word": str(session_payload.get("domain_word") or "domain"),
                "work_description": str(session_payload.get("work_description") or ""),
                "library_context": str(session_payload.get("library_context") or "(empty)"),
                "harness_files": dict(session_payload.get("harness_files") or {}),
                "editable_paths": tuple(session_payload.get("editable_paths") or ()),
                "editable_patterns": tuple(session_payload.get("editable_patterns") or ()),
                "max_evidence_chars": session_payload.get("max_evidence_chars"),
                "forbid_grader_verdicts": bool(session_payload.get("forbid_grader_verdicts", True)),
                "forbid_template_braces": bool(session_payload.get("forbid_template_braces", False)),
                "retry_error": str(session_payload.get("retry_error") or ""),
                "call_tag": str(session_payload.get("call_tag") or ""),
                "parent_snapshot_id": str(session_payload.get("parent_snapshot_id") or ""),
            },
        )
    ed_paths = tuple(session_payload.get("editable_paths") or ())
    stage_notes = {
        "dim": str(session_payload.get("dim") or "INV"),
        "k": int(session_payload.get("k", 1)),
        "index": int(session_payload.get("index", 1)),
        "round_t": session_payload.get("round_t"),
        "task_id": str(session_payload.get("task_id") or ""),
        "task_prompt": str(session_payload.get("task_prompt") or ""),
        "domain_word": str(session_payload.get("domain_word") or "domain"),
        "deliverable_word": str(session_payload.get("deliverable_word") or "deliverable"),
        "work_description": str(session_payload.get("work_description") or ""),
        "has_library": bool(session_payload.get("has_library", False)),
        "library_context": str(session_payload.get("library_context") or ""),
        "harness_files": dict(session_payload.get("harness_files") or {}),
        "editable_paths": list(ed_paths),
        "editable_patterns": list(session_payload.get("editable_patterns") or ()),
        "base_rollouts": [dict(r) for r in (session_payload.get("base_rollouts") or ())],
        "history_pool": [dict(p) for p in (session_payload.get("history_pool") or ())],
        "max_evidence_chars": session_payload.get("max_evidence_chars"),
        "max_trace_chars": int(session_payload.get("max_trace_chars", 4000)),
        "max_deliverable_chars": int(session_payload.get("max_deliverable_chars", 4000)),
        "forbid_grader_verdicts": bool(session_payload.get("forbid_grader_verdicts", True)),
        "forbid_template_braces": bool(session_payload.get("forbid_template_braces", False)),
        "retry_error": str(session_payload.get("retry_error") or ""),
        "call_tag": str(session_payload.get("call_tag") or ""),
        "parent_snapshot_id": str(session_payload.get("parent_snapshot_id") or ""),
    }
    return (
        "diagnose",
        DiagnoseInput(
            parent=parent_view,
            rollout=rollout,
            focus_paths=ed_paths,
            stage_notes=stage_notes,
        ),
    )


def _dispatch_diagnose_batch(
    runtime: Any,
    active_entries: Sequence[dict[str, Any]],
    *,
    workers: int,
    base_report: Mapping[str, Any],
    base_eval_id: str | None,
) -> dict[str, tuple[Any | None, Exception | None]]:
    """Run diagnose calls for a batch of active stage attempts, serially or concurrently."""
    results: dict[str, tuple[Any | None, Exception | None]] = {}
    width = max(1, min(int(workers), len(active_entries)))
    started_pairs = [(str(entry.get("attempt") or ""), str(entry.get("parent_snap") or "")) for entry in active_entries]

    if width == 1:
        for entry in active_entries:
            att = str(entry.get("attempt") or "")
            parent_snap = str(entry.get("parent_snap") or "")
            try:
                slot, req = _build_stage_request(
                    entry.get("session_payload") or {},
                    parent_view=runtime.view(parent_snap),
                    rollout=base_report,
                )
                diagnosis = runtime.compute(
                    f"{att}:diagnose",
                    runtime.operator_spec(slot),
                    request=req,
                    slot=slot,
                    role=slot,
                )
                results[att] = (diagnosis, None)
            except FAILURES as exc:
                results[att] = (None, exc)
        return results

    pending: set[Any] = set()
    handle_to_att: dict[Any, str] = {}
    queue = list(active_entries)
    try:
        while queue or pending:
            while queue and len(pending) < width:
                entry = queue.pop(0)
                att = str(entry.get("attempt") or "")
                parent_snap = str(entry.get("parent_snap") or "")
                slot, req = _build_stage_request(
                    entry.get("session_payload") or {},
                    parent_view=runtime.view(parent_snap),
                    rollout=base_report,
                )
                handle = runtime.submit_compute(
                    f"{att}:diagnose",
                    runtime.operator_spec(slot),
                    request=req,
                    slot=slot,
                    role=slot,
                )
                pending.add(handle)
                handle_to_att[handle] = att
            if not pending:
                break
            done = runtime.wait_any(pending)
            pending.discard(done)
            att = handle_to_att.pop(done)
            outcome = done.result()
            if outcome.failed:
                results[att] = (None, outcome.error)
            else:
                results[att] = (outcome.value, None)
    except BudgetExhausted:
        _drain_pending(runtime, pending)
        _close_started_attempts(runtime, started_pairs, "budget exhausted", parent_train_evaluation=base_eval_id)
        raise
    except BaseException:
        _drain_pending(runtime, pending)
        raise

    return results


def _format_rejected_retry_context(
    err: str,
    before_files: Mapping[str, str],
    after_files: Mapping[str, str],
    rejected_diff: str,
    *,
    max_chars: int,
) -> str:
    parts = [err, f"Rejected attempt diff:\n```diff\n{rejected_diff}\n```"]
    changed_blocks: list[str] = []
    used = 0
    for path in sorted(after_files):
        if before_files.get(path) == after_files.get(path):
            continue
        body = after_files.get(path, "")
        chunk = f"### `{path}` (previous attempt content)\n```\n{body}\n```"
        if used + len(chunk) > max_chars and changed_blocks:
            changed_blocks.append("...[additional previous attempt files truncated]")
            break
        if len(chunk) > max_chars:
            chunk = chunk[:max_chars] + "\n...[truncated]\n```"
        changed_blocks.append(chunk)
        used += len(chunk)
    if changed_blocks:
        parts.append(
            "Previous attempt modified files (preserve valid edits and fix the errors above):\n"
            + "\n\n".join(changed_blocks)
        )
    return "\n\n".join(parts)


def _materialize_and_validate(
    runtime: Any,
    *,
    entry: dict[str, Any],
    diagnosis: Any,
    config: Mapping[str, Any],
    base_report: Mapping[str, Any],
    base_eval_id: str | None,
    reference_eval_ids: Sequence[str],
    attempt_idx: int,
    max_attempts: int,
) -> tuple[dict[str, Any] | None, str | None]:
    """Run optimize + Harness^2 static validation + CO-RSI Filter for one stage attempt.

    Returns ``(stage_outcome, retry_error)``. When ``stage_outcome`` is non-None the stage is final;
    otherwise ``retry_error`` explains why the next retry attempt should run.
    """
    att = str(entry.get("attempt") or "")
    label = str(entry.get("label") or "")
    dim = str(entry.get("dim") or "")
    parent_snap = str(entry.get("parent_snap") or "")
    before_files: Mapping[str, str] = entry.get("before_files") or {}
    plan = decode_json_dict(getattr(diagnosis, "plan", None))
    notes = str(plan.get("notes") or getattr(diagnosis, "summary", "") or "").strip()

    parent_label = str(entry.get("parent_label") or "base")
    parse_err = str(plan.get("parse_error") or "").strip()
    allow_llm_fallback = (
        bool(parse_err)
        and attempt_idx >= max_attempts
        and plan.get("mode") == "llm_edit"
        and bool(notes)
    )
    if parse_err and not allow_llm_fallback:
        finish_no_change(runtime, att, parent_snap, f"parse error: {parse_err}", parent_train_evaluation=base_eval_id)
        if attempt_idx < max_attempts:
            return None, parse_err
        return (
            {
                "label": label,
                "dim": dim,
                "parent_label": parent_label,
                "snapshot_id": parent_snap,
                "attempt_id": None,
                "kept_base": False,
                "fell_back": True,
                "execution_failed": False,
                "error": parse_err[:400],
                "notes": notes,
                "diff": "(fell back to baseline)",
                "attempts": attempt_idx,
            },
            None,
        )

    if plan.get("keep_base") is True:
        finish_no_change(runtime, att, parent_snap, f"Harness2 {label} KEEP_BASE", parent_train_evaluation=base_eval_id)
        return (
            {
                "label": label,
                "dim": dim,
                "parent_label": parent_label,
                "snapshot_id": parent_snap,
                "attempt_id": None,
                "kept_base": True,
                "fell_back": False,
                "execution_failed": False,
                "error": "",
                "notes": notes or "KEEP_BASE",
                "diff": "(no changes relative to baseline)",
                "attempts": attempt_idx,
            },
            None,
        )

    editor_opts = entry.get("editor_opts") or {}
    editor_config_override = {
        "autotrigger_skills": bool(editor_opts.get("autotrigger_skills", True)),
        "always_on_max_chars": int(editor_opts.get("always_on_max_chars", 24000)),
    }
    try:
        new_snap, _receipt = runtime.edit(
            f"{att}:optimize",
            parent_snap,
            runtime.operator_spec("optimize"),
            request=diagnosis,
            origin_parent_id=parent_snap,
            slot="optimize",
            config_override=editor_config_override,
        )
    except FAILURES as exc:
        err = f"editor failed: {exc}"
        if runtime.terminal(att) is None:
            runtime.fail(att, err, stage="optimize")
        if attempt_idx < max_attempts:
            return None, err
        return (
            {
                "label": label,
                "dim": dim,
                "parent_label": parent_label,
                "snapshot_id": parent_snap,
                "attempt_id": None,
                "kept_base": False,
                "fell_back": True,
                "execution_failed": False,
                "error": err[:400],
                "notes": notes,
                "diff": "(fell back to baseline)",
                "attempts": attempt_idx,
            },
            None,
        )

    cand_snap = new_snap.snapshot_id if new_snap.snapshot_id != parent_snap else None
    if cand_snap is None:
        finish_no_change(runtime, att, parent_snap, f"Harness2 {label} unchanged", parent_train_evaluation=base_eval_id)
        return (
            {
                "label": label,
                "dim": dim,
                "parent_label": parent_label,
                "snapshot_id": parent_snap,
                "attempt_id": None,
                "kept_base": True,
                "fell_back": False,
                "execution_failed": False,
                "error": "",
                "notes": notes or "KEEP_BASE",
                "diff": "(no changes relative to baseline)",
                "attempts": attempt_idx,
            },
            None,
        )

    diff_obj = runtime.state.diff(cand_snap, against=parent_snap)
    mutation = dict(snapshot_id=cand_snap, diff=encode(diff_obj.files))
    after_files = snapshot_text_files(runtime, cand_snap)
    diff_budget = int(config.get("max_diff_chars", 4000))
    rejected_diff = build_unified_diff(
        before_files,
        after_files,
        from_label=parent_label,
        to_label=f"{label}_rejected",
        max_chars=diff_budget,
    )
    static_errors = validate_candidate_tree(
        before_files,
        after_files,
        config,
        editable_paths=entry.get("editable_paths"),
        editable_patterns=entry.get("editable_patterns") or (),
        readonly_patterns=entry.get("readonly_patterns") or (),
        no_access_patterns=entry.get("no_access_patterns") or (),
    )
    if static_errors:
        err = " | ".join(static_errors)
        runtime.record_candidate(
            att,
            parent_snap,
            mutation,
            base_report,
            reference_evaluations=list(reference_eval_ids),
        )
        if runtime.terminal(att) is None:
            runtime.finish_attempt(att, "rejected_filter", err[:400], parent=parent_snap, candidate=cand_snap)
        if attempt_idx < max_attempts:
            return None, _format_rejected_retry_context(
                err, before_files, after_files, rejected_diff, max_chars=diff_budget
            )
        return (
            {
                "label": label,
                "dim": dim,
                "parent_label": parent_label,
                "snapshot_id": parent_snap,
                "attempt_id": None,
                "kept_base": False,
                "fell_back": True,
                "execution_failed": False,
                "error": err[:400],
                "notes": notes,
                "diff": "(fell back to baseline)",
                "attempts": attempt_idx,
            },
            None,
        )

    runtime.record_candidate(
        att,
        parent_snap,
        mutation,
        base_report,
        reference_evaluations=list(reference_eval_ids),
    )

    try:
        check = runtime.compute(
            f"{att}:filter",
            runtime.operator_spec("filter"),
            request=FilterInput(
                parent=runtime.view(parent_snap),
                candidate=runtime.view(cand_snap),
                diff=diff_obj,
                rollout=base_report,
            ),
            target_snapshot_id=cand_snap,
            slot="filter",
            role="filter",
        )
    except FAILURES as exc:
        err = f"filter failed: {exc}"
        if runtime.terminal(att) is None:
            runtime.fail(att, err, stage="filter")
        if attempt_idx < max_attempts:
            return None, err
        return (
            {
                "label": label,
                "dim": dim,
                "parent_label": parent_label,
                "snapshot_id": parent_snap,
                "attempt_id": None,
                "kept_base": False,
                "fell_back": True,
                "execution_failed": False,
                "error": err[:400],
                "notes": notes,
                "diff": "(fell back to baseline)",
                "attempts": attempt_idx,
            },
            None,
        )

    if not check.accepted:
        err = str(check.reason or "rejected by filter")
        if runtime.terminal(att) is None:
            runtime.finish_attempt(att, "rejected_filter", err[:400], parent=parent_snap, candidate=cand_snap)
        if attempt_idx < max_attempts:
            return None, _format_rejected_retry_context(
                err, before_files, after_files, rejected_diff, max_chars=diff_budget
            )
        return (
            {
                "label": label,
                "dim": dim,
                "parent_label": parent_label,
                "snapshot_id": parent_snap,
                "attempt_id": None,
                "kept_base": False,
                "fell_back": True,
                "execution_failed": False,
                "error": err[:400],
                "notes": notes,
                "diff": "(fell back to baseline)",
                "attempts": attempt_idx,
            },
            None,
        )

    existing_terminal = runtime.terminal(att)
    if existing_terminal is None:
        runtime.retain_update(att, parent_snap, cand_snap, f"Harness2 {label} accepted candidate")
    else:
        retained_cand = (existing_terminal.get("candidate") or {}).get("snapshot_id")
        if existing_terminal.get("status") not in ("updated", "promoted", "admitted") or retained_cand != cand_snap:
            return (
                {
                    "label": label,
                    "dim": dim,
                    "parent_label": parent_label,
                    "snapshot_id": parent_snap,
                    "attempt_id": None,
                    "kept_base": False,
                    "fell_back": True,
                    "execution_failed": False,
                    "error": f"attempt {att} already closed with status={existing_terminal.get('status')!r}",
                    "notes": notes,
                    "diff": "(fell back to baseline)",
                    "attempts": attempt_idx,
                },
                None,
            )
    summary = diff_summary(before_files, after_files)
    diff_text = build_unified_diff(
        before_files,
        after_files,
        from_label=parent_label,
        to_label=label,
        max_chars=int(config.get("max_diff_chars", 4000)),
    )
    return (
        {
            "label": label,
            "dim": dim,
            "parent_label": parent_label,
            "snapshot_id": cand_snap,
            "attempt_id": att,
            "kept_base": not summary.get("changed", False),
            "fell_back": False,
            "execution_failed": False,
            "error": "",
            "notes": notes,
            "diff": diff_text,
            "attempts": attempt_idx,
        },
        None,
    )


def run_edit_stage_batch(
    runtime: Any,
    specs: Sequence[dict[str, Any]],
    *,
    config: Mapping[str, Any],
    base_report: Mapping[str, Any],
    base_eval_id: str | None,
    reference_eval_ids: Sequence[str],
    workers: int,
) -> list[dict[str, Any]]:
    """Run a batch of Propose/Compose/Consolidate stages with concurrent diagnose + validation retry."""
    if not specs:
        return []
    max_attempts = max(1, int(config.get("stage_attempts", 2)))
    final_by_label: dict[str, dict[str, Any]] = {}
    retry_errors: dict[str, str] = {}
    pending_specs = list(specs)

    for attempt_idx in range(1, max_attempts + 1):
        if not pending_specs:
            break
        active_entries: list[dict[str, Any]] = []
        started_pairs: list[tuple[str, str]] = []
        try:
            for spec in pending_specs:
                label = str(spec.get("label") or "")
                att = f"{spec.get('attempt_prefix')}-a{attempt_idx}"
                parent_snap = str(spec.get("parent_snapshot_id") or "")
                before_files = snapshot_text_files(runtime, parent_snap)
                ed_paths = editable_paths(runtime, parent_snap)
                ed_patterns = editable_scope_patterns(runtime)
                ro_patterns = readonly_scope_patterns(runtime)
                na_patterns = no_access_scope_patterns(runtime)
                parent_label = str(spec.get("parent_label") or "base")
                session_payload = dict(spec.get("session") or {})
                session_payload["harness_files"] = before_files
                session_payload["editable_paths"] = ed_paths
                session_payload["editable_patterns"] = ed_patterns
                session_payload["call_tag"] = f"{att}-improver"
                session_payload["forbid_grader_verdicts"] = bool(config.get("forbid_grader_verdicts", True))
                session_payload["forbid_template_braces"] = bool(config.get("forbid_template_braces", False))
                if retry_errors.get(label):
                    session_payload["retry_error"] = retry_errors.get(label)

                runtime.start(att, parent=parent_snap)
                started_pairs.append((att, parent_snap))
                editor_opts = {
                    "autotrigger_skills": bool(config.get("autotrigger_skills", True)),
                    "editable_paths": ed_paths,
                    "editable_patterns": ed_patterns,
                    "readonly_patterns": ro_patterns,
                    "no_access_patterns": na_patterns,
                    "always_on_max_chars": int(config.get("always_on_max_chars", 24000)),
                }
                active_entries.append(
                    {
                        "spec": spec,
                        "label": label,
                        "dim": str(spec.get("dim") or ""),
                        "parent_label": parent_label,
                        "attempt": att,
                        "parent_snap": parent_snap,
                        "before_files": before_files,
                        "editable_paths": ed_paths,
                        "editable_patterns": ed_patterns,
                        "readonly_patterns": ro_patterns,
                        "no_access_patterns": na_patterns,
                        "session_payload": session_payload,
                        "editor_opts": editor_opts,
                    }
                )

            diag_results = _dispatch_diagnose_batch(
                runtime,
                active_entries,
                workers=workers,
                base_report=base_report,
                base_eval_id=base_eval_id,
            )

            next_pending: list[dict[str, Any]] = []
            for entry in active_entries:
                att = str(entry.get("attempt") or "")
                label = str(entry.get("label") or "")
                parent_snap = str(entry.get("parent_snap") or "")
                diagnosis, err_exc = diag_results.get(att, (None, RuntimeError("missing diagnose result")))
                if err_exc is not None or diagnosis is None:
                    err_msg = str(err_exc or "diagnose failed")
                    if runtime.terminal(att) is None:
                        runtime.fail(att, err_msg, stage="diagnose")
                    final_by_label[label] = {
                        "label": label,
                        "dim": str(entry.get("dim") or ""),
                        "snapshot_id": parent_snap,
                        "attempt_id": None,
                        "kept_base": False,
                        "fell_back": True,
                        "execution_failed": True,
                        "error": err_msg[:400],
                        "notes": "",
                        "diff": "(fell back to baseline)",
                        "attempts": attempt_idx,
                    }
                    continue

                outcome, retry_err = _materialize_and_validate(
                    runtime,
                    entry=entry,
                    diagnosis=diagnosis,
                    config=config,
                    base_report=base_report,
                    base_eval_id=base_eval_id,
                    reference_eval_ids=reference_eval_ids,
                    attempt_idx=attempt_idx,
                    max_attempts=max_attempts,
                )
                if outcome is not None:
                    final_by_label[label] = outcome
                else:
                    retry_errors[label] = str(retry_err or "validation failed")
                    next_pending.append(entry.get("spec") or {})
            pending_specs = next_pending
        except BudgetExhausted:
            _close_started_attempts(
                runtime,
                started_pairs,
                "budget exhausted",
                parent_train_evaluation=base_eval_id,
            )
            raise

    return [final_by_label.get(str(spec.get("label") or ""), {}) for spec in specs]


def run_blind_selection(
    runtime: Any,
    *,
    step: int,
    task_id: str,
    task_prompt: str,
    recursion_mode: str,
    k: int,
    final_labels: Sequence[str],
    rollouts: Mapping[str, Mapping[str, Any]],
    config: Mapping[str, Any],
    anchor_snapshot: str,
    anchor_report: Mapping[str, Any],
    anchor_eval_id: str | None,
    suffix: str = "",
) -> dict[str, Any]:
    """Select one final candidate blindly from anonymized deliverables (bypassed when pool size == 1)."""
    delivered_pool: dict[str, str] = {}
    dropped: list[str] = []
    evidence_kind = "deliverable"

    for label in final_labels:
        rec = rollouts.get(label) or {}
        view = rec.get("view") or {}
        deliverable = str(view.get("deliverable") or "")
        if view.get("delivered") and deliverable.strip():
            delivered_pool[label] = deliverable
        else:
            dropped.append(label)

    if not delivered_pool:
        for label in final_labels:
            rec = rollouts.get(label) or {}
            view = rec.get("view") or {}
            trace = str(view.get("trace") or "")
            if view.get("ok") and trace.strip() and not trace.startswith("(no trajectory"):
                delivered_pool[label] = (
                    "(no direct deliverable produced; candidate shown via execution transcript)\n\n" + trace
                )
        if delivered_pool:
            evidence_kind = "trajectory"
            dropped = [lbl for lbl in dropped if lbl not in delivered_pool]

    if not delivered_pool:
        return {
            "ok": False,
            "trivial": False,
            "fallback": False,
            "chosen_id": "",
            "chosen_label": "",
            "why": "",
            "id_map": {},
            "dropped": dropped,
            "n_candidates": 0,
            "evidence": evidence_kind,
            "error": "no final candidate produced a deliverable",
        }

    if len(delivered_pool) == 1:
        sole = next(iter(delivered_pool))
        return {
            "ok": True,
            "trivial": True,
            "fallback": False,
            "chosen_id": "A",
            "chosen_label": sole,
            "why": "Single valid final candidate; delivered without a selector session.",
            "id_map": {"A": sole},
            "dropped": dropped,
            "n_candidates": 1,
            "evidence": evidence_kind,
            "error": "",
        }

    id_map = assign_anonymous_ids(list(delivered_pool), task_id=task_id, k=k, recursion_mode=recursion_mode)
    anon_candidates = {
        anon_id: {"artifact": delivered_pool.get(lbl, "")}
        for anon_id, lbl in sorted(id_map.items())
    }

    att = f"attempt-{step}-select{suffix}"
    runtime.start(att, parent=anchor_snapshot, control=True)
    try:
        diagnosis = runtime.compute(
            f"{att}:diagnose",
            runtime.operator_spec("blind_selector"),
            request={
                "parent": runtime.view(anchor_snapshot),
                "rollout": anchor_report,
                "task_id": task_id,
                "task_prompt": task_prompt,
                "candidates": anon_candidates,
                "deliverable_word": str(config.get("deliverable_word", "deliverable")),
                "work_description": str(config.get("work_description", "")),
                "call_tag": f"{att}-selector",
                "forbid_grader_verdicts": bool(config.get("forbid_grader_verdicts", True)),
            },
            slot="blind_selector",
            role="blind_selector",
        )
        finish_no_change(
            runtime,
            att,
            anchor_snapshot,
            "Harness2 blind selection",
            parent_train_evaluation=anchor_eval_id,
            stage="diagnose",
        )
    except FAILURES as exc:
        if runtime.terminal(att) is None:
            runtime.fail(att, f"selector failed: {exc}", stage="diagnose")
        fallback_lbl = sorted(delivered_pool)[0]
        fallback_id = next((aid for aid, lbl in id_map.items() if lbl == fallback_lbl), "")
        return {
            "ok": True,
            "trivial": False,
            "fallback": True,
            "chosen_id": fallback_id,
            "chosen_label": fallback_lbl,
            "why": "",
            "id_map": id_map,
            "dropped": dropped,
            "n_candidates": len(delivered_pool),
            "evidence": evidence_kind,
            "error": str(exc)[:400],
        }
    except BudgetExhausted:
        finish_no_change(
            runtime,
            att,
            anchor_snapshot,
            "Harness2 blind selection budget exhausted",
            parent_train_evaluation=anchor_eval_id,
            stage="diagnose",
        )
        raise

    parsed = decode_json_dict(getattr(diagnosis, "plan", None))
    if parsed.get("ok") and str(parsed.get("chosen_id") or "") in id_map:
        chosen_id = str(parsed.get("chosen_id") or "")
        return {
            "ok": True,
            "trivial": False,
            "fallback": False,
            "chosen_id": chosen_id,
            "chosen_label": id_map.get(chosen_id, ""),
            "why": str(parsed.get("why") or ""),
            "id_map": id_map,
            "dropped": dropped,
            "n_candidates": len(delivered_pool),
            "evidence": evidence_kind,
            "error": "",
        }

    fallback_lbl = sorted(delivered_pool)[0]
    fallback_id = next((aid for aid, lbl in id_map.items() if lbl == fallback_lbl), "")
    return {
        "ok": True,
        "trivial": False,
        "fallback": True,
        "chosen_id": fallback_id,
        "chosen_label": fallback_lbl,
        "why": str(parsed.get("why") or ""),
        "id_map": id_map,
        "dropped": dropped,
        "n_candidates": len(delivered_pool),
        "evidence": evidence_kind,
        "error": str(parsed.get("error") or "invalid selector reply")[:400],
    }


def run_experience_reflection(
    runtime: Any,
    *,
    step: int,
    task_id: str,
    task_prompt: str,
    selection_result: Mapping[str, Any],
    base_rollout_views: Sequence[Mapping[str, Any]],
    pool_entries: Sequence[Mapping[str, Any]],
    config: Mapping[str, Any],
    anchor_snapshot: str,
    anchor_report: Mapping[str, Any],
    anchor_eval_id: str | None,
    base_harness_files: Mapping[str, str] | None = None,
    adopted_harness_files: Mapping[str, str] | None = None,
    editable_file_paths: Sequence[str] = (),
) -> dict[str, Any]:
    """Run Harnessing-Level Experience Reflector over the complete task-local record."""
    if not selection_result.get("ok"):
        return {}

    att = f"attempt-{step}-reflect"
    runtime.start(att, parent=anchor_snapshot, control=True)
    try:
        diagnosis = runtime.compute(
            f"{att}:diagnose",
            runtime.operator_spec("reflector"),
            request={
                "parent": runtime.view(anchor_snapshot),
                "rollout": anchor_report,
                "task_id": task_id,
                "task_prompt": task_prompt,
                "chosen_label": str(selection_result.get("chosen_label") or ""),
                "chosen_why": str(selection_result.get("why") or ""),
                "id_map": dict(selection_result.get("id_map") or {}),
                "base_harness_files": dict(base_harness_files or {}),
                "adopted_harness_files": dict(adopted_harness_files or {}),
                "editable_paths": tuple(editable_file_paths),
                "base_rollouts": tuple(dict(r) for r in base_rollout_views),
                "pool": tuple(dict(p) for p in pool_entries),
                "work_description": str(config.get("work_description", "")),
                "max_evidence_chars": int(config.get("max_evidence_chars", 24000)),
                "call_tag": f"{att}-reflector",
                "forbid_grader_verdicts": bool(config.get("forbid_grader_verdicts", True)),
            },
            slot="reflector",
            role="reflector",
        )
        finish_no_change(
            runtime,
            att,
            anchor_snapshot,
            "Harness2 experience reflection",
            parent_train_evaluation=anchor_eval_id,
            stage="diagnose",
        )
    except FAILURES as exc:
        if runtime.terminal(att) is None:
            runtime.fail(att, f"reflector failed: {exc}", stage="diagnose")
        return {}
    except BudgetExhausted:
        finish_no_change(
            runtime,
            att,
            anchor_snapshot,
            "Harness2 experience reflection budget exhausted",
            parent_train_evaluation=anchor_eval_id,
            stage="diagnose",
        )
        raise

    parsed = decode_json_dict(getattr(diagnosis, "plan", None))
    exp = parsed.get("experience")
    if not isinstance(exp, Mapping) or not has_valid_experience(exp):
        return {}
    if bool(config.get("forbid_grader_verdicts", True)):
        violation = find_grader_verdict_violation({"EXPERIENCE.md": json.dumps(dict(exp), ensure_ascii=False)})
        if violation:
            return {}
    return dict(exp)


def evaluate_validation_candidate(
    runtime: Any,
    state: dict[str, Any],
    *,
    eval_key: str,
    snapshot_id: str,
    metric: str,
    direction: str,
) -> float | None:
    """Evaluate a candidate on Validation (strictly S-05 scalar tracking; never exposed to models)."""
    validated = state.setdefault("validated_snapshots", {})
    if snapshot_id in validated:
        existing = validated.get(snapshot_id) or {}
        score_val = existing.get("score")
        return float(score_val) if isinstance(score_val, (int, float)) else None

    try:
        val_report = runtime.evaluate(eval_key, snapshot_id, "val")
    except FAILURES:
        return None
    if not val_report.get("complete"):
        return None

    eval_id = str(val_report.get("evaluation_id") or eval_key)
    score = extract_rollout_telemetry_score(val_report, metric)
    if score is None:
        return None

    record_eval_id(state, eval_id)
    validated[snapshot_id] = {"eval_id": eval_id, "score": score}
    if is_strictly_better(score, state.get("best_val_score"), direction):
        state["best_snapshot_id"] = snapshot_id
        state["best_val_score"] = score
        state["best_val_eval_id"] = eval_id
    return score
