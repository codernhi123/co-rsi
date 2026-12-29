# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ADAS (Automated Design of Agentic Systems — Meta Agent Search) orchestrator for CO-RSI.

Paper:
    Automated Design of Agentic Systems
    (Shengran Hu, Cong Lu, Jeff Clune, ICLR 2025, arXiv:2408.08435v2)

Reference repository:
    URL: https://github.com/ShengranHu/ADAS
    Version: commit ``2702bee8fefda42255efc5be9f60e3bd3db96ae4`` (Apache-2.0)
    Core reference files:
        - ``_mgsm/search.py`` / ``_drop/search.py`` / ``_mmlu/search.py`` / ``_gpqa/search.py`` / ``_arc/search.py``
        - ``_mgsm/mgsm_prompt.py`` / ``_drop/drop_prompt.py`` / ``_mmlu/mmlu_prompt.py`` / ``_arc/arc_prompt.py``
        - ``_mgsm/utils.py`` (``bootstrap_confidence_interval``)
"""

from __future__ import annotations

import json
import random
from typing import Any

from corsi.algorithm.adas.archive import (
    extract_train_metrics,
    metric_direction,
    normalized_score,
    primary_metric_value,
    select_best_archive_entry,
    select_top_archive_candidates,
    snapshot_editable_files,
)
from corsi.algorithm.adas.config import normalize_config, prepare, validate_loop
from corsi.contracts.models import DiagnoseInput, FilterInput
from corsi.contracts.validation import InvalidEvaluationResult
from corsi.kernel.batching import FAILURES
from corsi.kernel.dispatch.worker import encode
from corsi.orchestration.context import runtime_seed
from corsi.substrate.metering.llm_meter import BudgetExhausted

__all__ = ["ADASOrchestrator", "Orchestrator", "normalize_config", "prepare", "validate_loop"]
configurable_operators = ("diagnose", "optimize", "filter")
fixed_operators = {}
RETIRES_ORCHESTRATOR_SEED = True

BASELINE_TRAIN_KEY = "adas:baseline:train"


def _editable_paths(runtime: Any, snapshot_id: str) -> tuple[str, ...]:
    view = runtime.view(snapshot_id)
    return tuple(path for path in sorted(view.files) if runtime.file_access(path) == "editable")


def _extract_example_tasks(runtime: Any, count: int) -> list[str]:
    if count <= 0:
        return []
    train_tasks = sorted(
        (task for task in runtime.tasks if getattr(task, "split", None) == "train"),
        key=lambda item: str(getattr(item, "task_id", "")),
    )
    examples: list[str] = []
    for task in train_tasks[:count]:
        public_input = getattr(task, "public_input", "")
        if isinstance(public_input, str):
            text = public_input.strip()
        else:
            text = json.dumps(public_input, ensure_ascii=False, indent=2)
        if len(text) > 1200:
            text = text[:1200] + "\n... [truncated]"
        if text:
            examples.append(text)
    return examples


def _select_smoke_tasks(train_task_ids: tuple[str, ...], count: int, seed: int) -> tuple[str, ...]:
    if count <= 0 or count >= len(train_task_ids):
        return train_task_ids
    rng = random.Random(seed)
    chosen = list(train_task_ids)
    rng.shuffle(chosen)
    return tuple(sorted(chosen[:count]))


def _parse_proposal_payload(diagnosis: Any, fallback_name: str, fallback_thought: str) -> tuple[dict[str, Any], list]:
    summary = getattr(diagnosis, "summary", "") if diagnosis is not None else ""
    try:
        parsed = json.loads(summary) if isinstance(summary, str) else {}
    except (TypeError, ValueError):
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    proposal = {
        "name": str(parsed.get("name") or fallback_name).strip(),
        "thought": str(parsed.get("thought") or fallback_thought).strip(),
        "operations": parsed.get("operations") if isinstance(parsed.get("operations"), list) else [],
    }
    messages = parsed.get("messages") if isinstance(parsed.get("messages"), list) else []
    return proposal, messages


def _evaluate_debug_trigger(
    metrics: dict[str, Any],
    config: dict[str, Any],
    direction: str,
) -> str | None:
    total = int(metrics.get("total_count") or 0)
    graded = int(metrics.get("graded_count") or 0)
    failed = int(metrics.get("failed_count") or 0)
    failure_rate = float(metrics.get("failure_rate") or 0.0)
    score = float(metrics.get("score") or 0.0)
    errors = list(metrics.get("error_samples") or ())
    err_detail = ("\nSample errors:\n" + "\n".join(errors)) if errors else ""

    if total > 0 and graded == 0:
        return f"Evaluation produced 0 graded tasks out of {total} ({failed} failed).{err_detail}"
    if total > 0 and failure_rate > config["max_task_failure_rate"]:
        return (
            f"Evaluation task failure rate {failure_rate:.2%} ({failed}/{total}) exceeded "
            f"max_task_failure_rate={config['max_task_failure_rate']:.2%}.{err_detail}"
        )
    min_score = config.get("min_valid_score")
    if min_score is not None and direction == "maximize" and score < min_score:
        return (
            f"All 0 / near-zero accuracy: Train score={score:.4f} < min_valid_score={min_score:.4f}.{err_detail}"
        )
    return None


def _resolve_edit_base(
    runtime: Any,
    ctx_root: str,
    baseline_report: dict[str, Any],
    archive: list[dict[str, Any]],
    config: dict[str, Any],
    direction: str,
) -> tuple[str, dict[str, Any]]:
    if config["edit_base_policy"] == "best" and archive:
        best = select_best_archive_entry(archive, direction)
        sid = str(best.get("snapshot_id") or ctx_root)
        eid = best.get("train_eval_id")
        if sid != ctx_root and isinstance(eid, str) and eid:
            return sid, runtime.evaluation_report(eid)
    return ctx_root, baseline_report


def _save_try_outcome(runtime: Any, attempt: str, outcome: dict[str, Any]) -> dict[str, Any]:
    runtime.record(f"adas:{attempt}:outcome", outcome)
    runtime.checkpoint("adas:try-recorded")
    return outcome


def _run_smoke_check(
    runtime: Any,
    attempt: str,
    candidate_id: str,
    train_task_ids: tuple[str, ...],
    metric: str,
    direction: str,
    config: dict[str, Any],
    seed: int,
) -> tuple[bool, str | None, bool]:
    """Run optional smoke evaluation on a Train subset. Returns (ok, error_msg, interrupted)."""
    smoke_size = config["smoke_eval_size"]
    if smoke_size <= 0:
        return True, None, False
    smoke_tasks = _select_smoke_tasks(train_task_ids, smoke_size, seed)
    try:
        smoke_report = runtime.evaluate(
            f"{attempt}:smoke",
            candidate_id,
            "train",
            attempt=attempt,
            task_ids=smoke_tasks,
        )
    except FAILURES as exc:
        return False, f"Smoke evaluation failed: {exc}", False
    if not smoke_report["complete"]:
        return False, None, True
    smoke_metrics = extract_train_metrics(
        smoke_report,
        metric,
        direction,
        bootstrap_samples=min(100, config["bootstrap_samples"]),
        bootstrap_confidence=config["bootstrap_confidence"],
        seed=seed,
    )
    if smoke_metrics["non_empty_count"] < config["smoke_min_non_empty"]:
        errors = list(smoke_metrics.get("error_samples") or ())
        suffix = ("\nSample errors:\n" + "\n".join(errors)) if errors else ""
        return (
            False,
            (
                f"Smoke test non-empty output count {smoke_metrics['non_empty_count']} "
                f"< smoke_min_non_empty={config['smoke_min_non_empty']}.{suffix}"
            ),
            False,
        )
    if smoke_metrics["total_count"] > 0 and smoke_metrics["graded_count"] == 0:
        errors = list(smoke_metrics.get("error_samples") or ())
        suffix = ("\nSample errors:\n" + "\n".join(errors)) if errors else ""
        return False, f"Smoke test produced 0 graded tasks.{suffix}", False
    return True, None, False


def _execute_single_try(
    runtime: Any,
    config: dict[str, Any],
    *,
    gen: int,
    debug_step: int,
    edit_base: str,
    edit_base_report: dict[str, Any],
    archive: list[dict[str, Any]],
    example_tasks: list[str],
    train_task_ids: tuple[str, ...],
    metric: str,
    direction: str,
    objective: str,
    prev_messages: list[dict[str, str]],
    prev_proposal: dict[str, Any],
    prev_error: str | None,
) -> tuple[dict[str, Any], bool]:
    """Run one diagnose -> optimize -> filter -> smoke -> train cycle. Returns (outcome, interrupted)."""
    attempt = f"attempt-{gen}-try-{debug_step}"
    saved = runtime.load_record(f"adas:{attempt}:outcome")
    if saved is not None:
        return saved, False

    if runtime.stop_reason() and not runtime.started(attempt):
        return {}, True

    runtime.start(attempt, parent=edit_base, round_number=gen)
    editable_paths = _editable_paths(runtime, edit_base)
    mode = "propose" if debug_step == 1 else "debug"
    diagnose_cfg = ((runtime.config.get("operators") or {}).get("diagnose") or {}).get("config") or {}
    edit_budget = diagnose_cfg.get("edit_budget")
    effective_evidence_chars = diagnose_cfg.get("max_evidence_chars") or config["max_evidence_chars"]
    # 1. Meta Agent propose (with self-reflection) or debug-reflection
    try:
        diagnosis = runtime.compute(
            f"{attempt}:diagnose",
            runtime.operator_spec("diagnose"),
            request=DiagnoseInput(
                parent=runtime.view(edit_base),
                rollout=edit_base_report,
                focus_paths=tuple(editable_paths),
                stage_notes=dict(
                    mode=mode,
                    generation=gen,
                    debug_step=debug_step,
                    archive=tuple(archive),
                    example_tasks=tuple(example_tasks),
                    messages=tuple(prev_messages),
                    last_proposal=dict(prev_proposal),
                    error_message=prev_error or "",
                ),
            ),
            config_override=dict(
                objective=objective,
                domain_description=config["domain_description"],
                include_reference_patterns=config["include_reference_patterns"],
                primary_metric=metric,
                direction=direction,
                reflection_rounds=config["reflection_rounds"],
                proposal_max_retries=config["proposal_max_retries"],
                max_evidence_chars=effective_evidence_chars,
                edit_budget=edit_budget,
            ),
            slot="diagnose",
            role="diagnose",
        )
    except BudgetExhausted:
        if runtime.terminal(attempt) is None:
            runtime.fail(attempt, runtime.stop_reason() or "budget_exhausted")
        raise
    except FAILURES as exc:
        runtime.fail(attempt, str(exc))
        preserved_error = prev_error if (mode == "debug" and prev_error) else f"Meta Agent {mode} failed: {exc}"
        return (
            _save_try_outcome(
                runtime,
                attempt,
                dict(
                    attempt=attempt,
                    status="failed",
                    needs_debug=mode != "propose",
                    error_message=preserved_error,
                    proposal=prev_proposal,
                    messages=prev_messages,
                ),
            ),
            False,
        )

    fallback_name = prev_proposal.get("name") or f"ADAS Agent Gen {gen}"
    fallback_thought = prev_proposal.get("thought") or ""
    proposal, messages = _parse_proposal_payload(diagnosis, fallback_name, fallback_thought)

    # 2. Apply operations to CandidateWorkspace
    try:
        new_snap, _receipt = runtime.edit(
            f"{attempt}:optimize",
            edit_base,
            runtime.operator_spec("optimize"),
            request=diagnosis,
            origin_parent_id=edit_base,
            slot="optimize",
        )
    except BudgetExhausted:
        if runtime.terminal(attempt) is None:
            runtime.fail(attempt, runtime.stop_reason() or "budget_exhausted")
        raise
    except FAILURES as exc:
        runtime.fail(attempt, str(exc))
        return (
            _save_try_outcome(
                runtime,
                attempt,
                dict(
                    attempt=attempt,
                    status="failed",
                    needs_debug=True,
                    error_message=f"Applying proposed edits failed: {exc}",
                    proposal=proposal,
                    messages=messages,
                ),
            ),
            False,
        )

    candidate_id = new_snap.snapshot_id if new_snap.snapshot_id != edit_base else None
    if candidate_id is None:
        reason = "Candidate produced no changes relative to the base workspace."
        try:
            runtime.finish_attempt(attempt, "no_change", reason, parent=edit_base)
        except InvalidEvaluationResult:
            runtime.fail(attempt, reason)
        return (
            _save_try_outcome(
                runtime,
                attempt,
                dict(
                    attempt=attempt,
                    status="no_change",
                    needs_debug=True,
                    error_message=reason,
                    proposal=proposal,
                    messages=messages,
                ),
            ),
            False,
        )

    diff_obj = runtime.state.diff(candidate_id, against=edit_base)
    mutation = dict(snapshot_id=candidate_id, diff=encode(diff_obj.files))
    runtime.record_candidate(attempt, edit_base, mutation, edit_base_report)

    # 3. Filter validation
    try:
        check = runtime.compute(
            f"{attempt}:filter",
            runtime.operator_spec("filter"),
            request=FilterInput(
                parent=runtime.view(edit_base),
                candidate=runtime.view(candidate_id),
                diff=diff_obj,
                rollout=edit_base_report,
            ),
            target_snapshot_id=candidate_id,
            slot="filter",
            role="filter",
        )
    except BudgetExhausted:
        if runtime.terminal(attempt) is None:
            runtime.fail(attempt, runtime.stop_reason() or "budget_exhausted")
        raise
    except FAILURES as exc:
        runtime.fail(attempt, str(exc))
        return (
            _save_try_outcome(
                runtime,
                attempt,
                dict(
                    attempt=attempt,
                    status="failed",
                    needs_debug=True,
                    candidate_id=candidate_id,
                    error_message=f"Filter execution error: {exc}",
                    proposal=proposal,
                    messages=messages,
                ),
            ),
            False,
        )

    if not check.accepted:
        reason = f"Filter validation failed: {check.reason}"
        runtime.finish_attempt(attempt, "rejected_filter", check.reason, parent=edit_base, candidate=candidate_id)
        return (
            _save_try_outcome(
                runtime,
                attempt,
                dict(
                    attempt=attempt,
                    status="rejected_filter",
                    needs_debug=True,
                    candidate_id=candidate_id,
                    error_message=reason,
                    proposal=proposal,
                    messages=messages,
                ),
            ),
            False,
        )

    # 4. Optional smoke pre-check on Train subset
    smoke_seed = runtime_seed(runtime, config) + gen * 131 + debug_step * 17
    try:
        smoke_ok, smoke_err, smoke_interrupted = _run_smoke_check(
            runtime, attempt, candidate_id, train_task_ids, metric, direction, config, smoke_seed
        )
    except BudgetExhausted:
        if runtime.terminal(attempt) is None:
            runtime.fail(attempt, runtime.stop_reason() or "budget_exhausted")
        raise
    if smoke_interrupted:
        return {}, True
    if not smoke_ok:
        runtime.finish_attempt(
            attempt, "rejected_filter", smoke_err or "smoke_failed", parent=edit_base, candidate=candidate_id
        )
        return (
            _save_try_outcome(
                runtime,
                attempt,
                dict(
                    attempt=attempt,
                    status="rejected_filter",
                    needs_debug=True,
                    candidate_id=candidate_id,
                    error_message=smoke_err or "Smoke evaluation failed.",
                    proposal=proposal,
                    messages=messages,
                ),
            ),
            False,
        )

    # 5. Full Train evaluation
    train_eval_id = f"{attempt}:train"
    try:
        report = runtime.evaluate(train_eval_id, candidate_id, "train", attempt=attempt)
    except BudgetExhausted:
        if runtime.terminal(attempt) is None:
            runtime.fail(attempt, runtime.stop_reason() or "budget_exhausted")
        raise
    except FAILURES as exc:
        runtime.fail(attempt, str(exc))
        return (
            _save_try_outcome(
                runtime,
                attempt,
                dict(
                    attempt=attempt,
                    status="failed",
                    needs_debug=True,
                    candidate_id=candidate_id,
                    error_message=f"Train evaluation error: {exc}",
                    proposal=proposal,
                    messages=messages,
                ),
            ),
            False,
        )
    if not report["complete"]:
        return {}, True

    boot_seed = runtime_seed(runtime, config) + gen * 997 + debug_step * 31
    metrics = extract_train_metrics(
        report,
        metric,
        direction,
        bootstrap_samples=config["bootstrap_samples"],
        bootstrap_confidence=config["bootstrap_confidence"],
        seed=boot_seed,
    )
    debug_err = _evaluate_debug_trigger(metrics, config, direction)
    final_step = debug_step >= config["debug_max"]
    within_failure_cap = metrics["failure_rate"] <= config["max_task_failure_rate"]
    accept_anyway = (
        final_step and config["accept_low_score_on_final_debug"] and metrics["graded_count"] > 0 and within_failure_cap
    )

    if debug_err is not None and not accept_anyway:
        runtime.finish_attempt(attempt, "rejected_filter", debug_err, parent=edit_base, candidate=candidate_id)
        return (
            _save_try_outcome(
                runtime,
                attempt,
                dict(
                    attempt=attempt,
                    status="rejected_filter",
                    needs_debug=True,
                    candidate_id=candidate_id,
                    train_eval_id=train_eval_id,
                    score=metrics["score"],
                    fitness=metrics["fitness"],
                    error_message=debug_err,
                    proposal=proposal,
                    messages=messages,
                ),
            ),
            False,
        )

    runtime.retain_update(
        attempt,
        edit_base,
        candidate_id,
        f"ADAS gen {gen} ({proposal.get('name', 'agent')}): {metrics['fitness']}",
    )
    return (
        _save_try_outcome(
            runtime,
            attempt,
            dict(
                attempt=attempt,
                status="evaluated",
                needs_debug=False,
                parent_id=edit_base,
                candidate_id=candidate_id,
                train_eval_id=train_eval_id,
                score=metrics["score"],
                fitness=metrics["fitness"],
                median=metrics["median"],
                ci_lower=metrics["ci_lower"],
                ci_upper=metrics["ci_upper"],
                proposal=proposal,
                messages=messages,
            ),
        ),
        False,
    )


def _select_final_on_validation(
    runtime: Any,
    root: str,
    archive: list[dict[str, Any]],
    config: dict[str, Any],
    metric: str,
    direction: str,
) -> tuple[str, str | None, list[dict[str, Any]]]:
    """Evaluate root first, then top Train archive candidates on held-out Validation and pick the winner."""
    ranked_ids = select_top_archive_candidates(archive, root, direction, config["max_val_candidates"])
    # Always evaluate root first so partial Validation under budget stop still compares against baseline.
    candidate_ids = [root, *(sid for sid in ranked_ids if sid != root)]
    archive_by_sid = {
        str(entry.get("snapshot_id")): entry for entry in archive if isinstance(entry.get("snapshot_id"), str)
    }
    val_entries: list[dict[str, Any]] = []
    for sid in candidate_ids:
        if runtime.stop_reason():
            break
        eval_id = f"adas:val:{sid}"
        try:
            report = runtime.evaluate(eval_id, sid, "val")
        except BudgetExhausted:
            break
        except FAILURES:
            continue
        if not report["complete"]:
            break
        val_score = primary_metric_value(report, metric)
        val_entries.append(dict(snapshot_id=sid, eval_id=eval_id, score=val_score))

    if not val_entries:
        return root, None, []

    def _val_sort_key(item: dict[str, Any]):
        sid = item["snapshot_id"]
        arch = archive_by_sid.get(sid) or {}
        train_score = float(arch.get("score", 0.0))
        gen = arch.get("generation")
        gen_rank = 0 if gen == "initial" else int(gen or 0)
        return (
            -normalized_score(item["score"], direction),
            0 if sid == root else 1,
            -normalized_score(train_score, direction),
            gen_rank,
            sid,
        )

    winner = sorted(val_entries, key=_val_sort_key)[0]
    return winner["snapshot_id"], winner["eval_id"], val_entries


def _build_archive_entry(
    runtime: Any,
    *,
    generation: int | str,
    name: str,
    thought: str,
    snapshot_id: str,
    parent_id: str | None,
    train_eval_id: str,
    metrics_or_outcome: dict[str, Any],
    debug_attempts: int,
) -> dict[str, Any]:
    editable = _editable_paths(runtime, snapshot_id)
    files = snapshot_editable_files(runtime, snapshot_id, editable)
    return dict(
        generation=generation,
        name=name,
        thought=thought,
        fitness=metrics_or_outcome["fitness"],
        score=float(metrics_or_outcome["score"]),
        median=float(metrics_or_outcome.get("median", metrics_or_outcome["score"])),
        ci_lower=float(metrics_or_outcome.get("ci_lower", metrics_or_outcome["score"])),
        ci_upper=float(metrics_or_outcome.get("ci_upper", metrics_or_outcome["score"])),
        snapshot_id=snapshot_id,
        parent_id=parent_id,
        train_eval_id=train_eval_id,
        debug_attempts=debug_attempts,
        files=files,
    )


class ADASOrchestrator:
    """Meta Agent Search outer loop over an ever-growing archive of agentic designs."""

    @staticmethod
    def run(ctx):
        runtime = ctx.runtime
        config = normalize_config(dict(ctx.config))
        metric = runtime.config["primary_metric"]
        if metric is None:
            raise ValueError("ADAS requires a declared primary metric")

        train_task_ids = tuple(task.task_id for task in runtime.tasks if task.split == "train")
        baseline = runtime.evaluate(BASELINE_TRAIN_KEY, ctx.root, "train")
        if not baseline["complete"]:
            return runtime.finish_selected(runtime.stop_reason() or "baseline_failed", [], None)

        direction = metric_direction(baseline, metric)
        base_metrics = extract_train_metrics(
            baseline,
            metric,
            direction,
            bootstrap_samples=config["bootstrap_samples"],
            bootstrap_confidence=config["bootstrap_confidence"],
            seed=runtime_seed(runtime, config),
        )
        root_entry = _build_archive_entry(
            runtime,
            generation="initial",
            name=config["initial_name"],
            thought=config["initial_thought"],
            snapshot_id=ctx.root,
            parent_id=None,
            train_eval_id=BASELINE_TRAIN_KEY,
            metrics_or_outcome=base_metrics,
            debug_attempts=0,
        )

        archive = [root_entry]
        versions = [ctx.root]
        generation_log: list[dict[str, Any]] = []
        started_attempts: list[str] = []

        start, saved_state = runtime.import_round("adas")
        if saved_state:
            archive = list(saved_state.get("archive") or archive)
            versions = list(saved_state.get("versions") or versions)
            generation_log = list(saved_state.get("generation_log") or ())
            started_attempts = list(saved_state.get("started_attempts") or ())

        started_set = set(started_attempts)
        max_attempts = int(getattr(runtime, "max_attempts", 0) or 0)
        if runtime.max_attempts == 0:
            winner_id, winner_eval_id, val_entries = _select_final_on_validation(
                runtime, ctx.root, archive, config, metric, direction
            )
            best_train = select_best_archive_entry(archive, direction)
            return runtime.finish_selected(
                "evaluation_only",
                versions,
                winner_id,
                selected_evaluation=winner_eval_id,
                search=dict(
                    algorithm="adas",
                    completed_generations=start,
                    archive_size=len(archive),
                    best_train=dict(
                        generation=best_train.get("generation"),
                        name=best_train.get("name"),
                        snapshot_id=best_train.get("snapshot_id"),
                        score=best_train.get("score"),
                        fitness=best_train.get("fitness"),
                    ),
                    generation_log=generation_log,
                    validation_candidates=val_entries,
                ),
            )

        example_tasks = _extract_example_tasks(runtime, config["example_task_count"])
        optimize_cfg = ((runtime.config.get("operators") or {}).get("optimize") or {}).get("config") or {}
        objective = (
            config["domain_description"]
            or str(optimize_cfg.get("objective") or "")
            or "Design novel, high-performing agentic systems in code."
        )

        completed_generations = start
        stop_reason = None

        for gen in range(start + 1, config["n_generation"] + 1):
            if runtime.stop_reason():
                stop_reason = runtime.stop_reason()
                break

            edit_base, edit_base_report = _resolve_edit_base(
                runtime, ctx.root, baseline, archive, config, direction
            )
            prev_messages: list[dict[str, str]] = []
            prev_proposal: dict[str, Any] = {}
            prev_error: str | None = None
            accepted_outcome: dict[str, Any] | None = None
            debug_attempts_used = 0
            interrupted = False

            for debug_step in range(1, config["debug_max"] + 1):
                attempt_key = f"attempt-{gen}-try-{debug_step}"
                already_known = (
                    attempt_key in started_set
                    or runtime.load_record(f"adas:{attempt_key}:outcome") is not None
                    or runtime.started(attempt_key)
                )
                if not already_known and max_attempts > 0 and len(started_attempts) >= max_attempts:
                    stop_reason = "attempt_limit"
                    interrupted = True
                    break
                if attempt_key not in started_set:
                    started_attempts.append(attempt_key)
                    started_set.add(attempt_key)
                debug_attempts_used = debug_step
                try:
                    outcome, interrupted = _execute_single_try(
                        runtime,
                        config,
                        gen=gen,
                        debug_step=debug_step,
                        edit_base=edit_base,
                        edit_base_report=edit_base_report,
                        archive=archive,
                        example_tasks=example_tasks,
                        train_task_ids=train_task_ids,
                        metric=metric,
                        direction=direction,
                        objective=objective,
                        prev_messages=prev_messages,
                        prev_proposal=prev_proposal,
                        prev_error=prev_error,
                    )
                except BudgetExhausted:
                    stop_reason = runtime.stop_reason() or "budget_exhausted"
                    interrupted = True
                    break

                if interrupted:
                    stop_reason = runtime.stop_reason() or "interrupted"
                    break

                if outcome.get("status") == "evaluated":
                    accepted_outcome = outcome
                    break

                prev_messages = list(outcome.get("messages") or prev_messages)
                prev_proposal = dict(outcome.get("proposal") or prev_proposal)
                prev_error = str(outcome.get("error_message") or "Evaluation error occurred.")
                if not outcome.get("needs_debug", True):
                    break

            if interrupted:
                break

            if accepted_outcome is not None:
                proposal = accepted_outcome.get("proposal") or {}
                entry = _build_archive_entry(
                    runtime,
                    generation=gen,
                    name=str(proposal.get("name") or f"ADAS Agent Gen {gen}"),
                    thought=str(proposal.get("thought") or ""),
                    snapshot_id=str(accepted_outcome["candidate_id"]),
                    parent_id=str(accepted_outcome.get("parent_id") or edit_base),
                    train_eval_id=str(accepted_outcome["train_eval_id"]),
                    metrics_or_outcome=accepted_outcome,
                    debug_attempts=debug_attempts_used,
                )
                archive.append(entry)
                if entry["snapshot_id"] not in versions:
                    versions.append(entry["snapshot_id"])
                generation_log.append(
                    dict(
                        generation=gen,
                        status="archived",
                        name=entry["name"],
                        snapshot_id=entry["snapshot_id"],
                        score=entry["score"],
                        fitness=entry["fitness"],
                        debug_attempts=debug_attempts_used,
                    )
                )
            else:
                generation_log.append(
                    dict(
                        generation=gen,
                        status="discarded",
                        name=str(prev_proposal.get("name") or f"ADAS Agent Gen {gen}"),
                        snapshot_id=None,
                        score=None,
                        fitness=None,
                        debug_attempts=debug_attempts_used,
                        error=prev_error or "Failed after debug_max attempts",
                    )
                )

            completed_generations = gen
            runtime.commit_round(
                "adas",
                gen - 1,
                dict(
                    archive=archive,
                    versions=versions,
                    generation_log=generation_log,
                    started_attempts=started_attempts,
                ),
                versions,
                baseline=BASELINE_TRAIN_KEY,
            )
            runtime.checkpoint("adas:round-committed")

        winner_id, winner_eval_id, val_entries = _select_final_on_validation(
            runtime, ctx.root, archive, config, metric, direction
        )
        best_train = select_best_archive_entry(archive, direction)
        final_reason = stop_reason or runtime.stop_reason() or "max_generations"
        return runtime.finish_selected(
            final_reason,
            versions,
            winner_id,
            selected_evaluation=winner_eval_id,
            search=dict(
                algorithm="adas",
                completed_generations=completed_generations,
                archive_size=len(archive),
                best_train=dict(
                    generation=best_train.get("generation"),
                    name=best_train.get("name"),
                    snapshot_id=best_train.get("snapshot_id"),
                    score=best_train.get("score"),
                    fitness=best_train.get("fitness"),
                ),
                generation_log=generation_log,
                validation_candidates=val_entries,
            ),
        )


Orchestrator = ADASOrchestrator
