# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AutoSaddler orchestrator for CO-RSI.

Paper:
    AutoSaddler: Automatic Harness Optimization with Durable Updates from Agent Execution Traces
    (Sungho Park, Wonjoong Kim, Rongyuan Tan, Jue Zhang, Wook-Shin Han, Pengfei Gao,
    Chanyoung Park, Yongqiang Yao, Rao Fu, Elsie Nallipogu, Qingwei Lin, Saravan Rajmohan,
    Dongmei Zhang; POSTECH / KAIST / SUSTech / Microsoft; NeurIPS 2026; arXiv:2608.23041v1)

Reference repository:
    URL: https://github.com/microsoft/AutoSaddler (MIT License)
    Commit: bb0217ae9743e5e1bc3428458fd2d75be3f67894 (main)
    Core reference files:
        - ``src/autosaddler/v2/core/engine.py``
        - ``src/autosaddler/v2/core/policies.py``
        - ``src/autosaddler/v2/core/domain.py``
        - ``src/autosaddler/v2/core/run_state.py``
        - ``src/autosaddler/v2/harness/component_map.py``
        - ``src/autosaddler/v2/harness/git.py``
        - ``src/autosaddler/v2/prompting/history.py``
        - ``src/autosaddler/v2/plugins/meta_are/prompt_pack.py``
        - ``src/autosaddler/v2/plugins/meta_are/verification.py``
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from corsi.algorithm.autosaddler.config import normalize_config, prepare
from corsi.algorithm.autosaddler.evodag import (
    all_cases_passing,
    allocate_candidate_id,
    build_history_summary,
    compare_matched_valid,
    compute_diff_summary,
    create_initial_state,
    extract_metric_value,
    resolve_patch_phase,
    select_minibatch,
    verify_candidate_patch,
)
from corsi.algorithm.autosaddler.sessions import (
    all_state_snapshots,
    compose_working_parent,
    decode_json_dict,
    drain_pending_reflections,
    editable_paths,
    finalize_selection,
    finish_no_change,
    metric_info,
    record_eval_usage,
    run_evolution_selection,
    snapshot_files,
)
from corsi.contracts.models import DiagnoseInput, FilterInput
from corsi.kernel.batching import FAILURES
from corsi.kernel.dispatch.worker import encode
from corsi.orchestration.context import runtime_seed
from corsi.substrate.metering.llm_meter import BudgetExhausted

__all__ = ["AutoSaddlerOrchestrator", "Orchestrator", "normalize_config", "prepare"]
configurable_operators = ("diagnose", "optimize", "filter")
ALLOW_EXTENDED_READONLY_ROLES = True
required_training_splits = frozenset({"train"})
RETIRES_ORCHESTRATOR_SEED = True

BASELINE_VAL_KEY = "baseline"
_finish_no_change = finish_no_change


def _is_final_iteration(
    state: Mapping[str, Any],
    *,
    iteration: int,
    start_iter: int,
    max_iterations: int,
    max_attempts: int,
    max_rollouts: Any,
    stop_reason: str | None,
) -> bool:
    if stop_reason is not None:
        return True
    if iteration + 1 >= max_iterations:
        return True
    if (iteration + 1 - start_iter) >= max_attempts:
        return True
    return max_rollouts is not None and int(state.get("attempted_rollouts", 0)) >= int(max_rollouts)


def _commit_iteration(
    runtime: Any,
    config: Mapping[str, Any],
    state: dict[str, Any],
    *,
    iteration: int,
    start_iter: int,
    max_iterations: int,
    max_attempts: int,
    max_rollouts: Any,
    stop_reason: str | None,
    metric: str,
) -> None:
    """Persist round checkpoint (0-based index), draining trailing reflections before final commit."""
    state["completed_iterations"] = iteration + 1
    if (
        state.get("pending_reflections")
        and not runtime.stop_reason()
        and _is_final_iteration(
            state,
            iteration=iteration,
            start_iter=start_iter,
            max_iterations=max_iterations,
            max_attempts=max_attempts,
            max_rollouts=max_rollouts,
            stop_reason=stop_reason,
        )
    ):
        drain_pending_reflections(runtime, config, state, metric=metric)
    runtime.commit_round("autosaddler", iteration, state, all_state_snapshots(state))


def _record_aborted_iteration(
    state: dict[str, Any],
    *,
    iteration: int,
    batch_case_ids: Sequence[str],
    selection_prov: Mapping[str, Any],
    patch_phase: str,
    parent_ids: Sequence[str],
    comp_sources: Mapping[str, str],
    working_parent_cid: str,
    selected_parent_cid: str,
    outcome: str,
    verification_failure: str,
    train_before_score: float | None = None,
) -> None:
    record: dict[str, Any] = {
        "iteration": iteration,
        "train_case_ids": list(batch_case_ids),
        "selection_provenance": dict(selection_prov),
        "patch_phase": patch_phase,
        "selection_parent_ids": list(parent_ids),
        "component_sources": dict(comp_sources),
        "working_parent_cid": working_parent_cid,
        "child_cid": None,
        "accepted": False,
        "outcome": outcome,
        "verification_failure": verification_failure,
    }
    if train_before_score is not None:
        record["train_before_score"] = train_before_score
    state.setdefault("iterations", []).append(record)
    state["last_resulting_cid"] = selected_parent_cid


class AutoSaddlerOrchestrator:
    """Offline mini-batch harness optimizer with Phased Patch Scheduling, Reflection, and EvoDAG."""

    @staticmethod
    def run(ctx: Any) -> dict[str, Any]:
        runtime = ctx.runtime
        config = normalize_config(dict(ctx.config))
        train_task_ids = tuple(task.task_id for task in runtime.tasks if task.split == "train")
        val_task_ids = tuple(task.task_id for task in runtime.tasks if task.split == "val")
        run_seed = runtime_seed(runtime, config)
        dev_policy = str(config.get("development_policy") or "full_on_accept")

        # 1. Evaluate seed baseline on Validation split only when development evaluation is enabled
        baseline_report: dict[str, Any] | None = None
        if dev_policy != "never" and val_task_ids:
            baseline_report = runtime.evaluate(BASELINE_VAL_KEY, ctx.root, "val")
            if not baseline_report.get("complete"):
                return runtime.finish_selected(runtime.stop_reason() or "baseline_failed", [], None)
            metric, direction = metric_info(runtime, config, baseline_report)
            seed_dev_score = extract_metric_value(baseline_report, metric)
            seed_dev_eval_id: str | None = BASELINE_VAL_KEY
        else:
            metric = str(config.get("primary_metric") or runtime.config.get("primary_metric") or "score")
            direction = "maximize"
            seed_dev_score = None
            seed_dev_eval_id = None

        state = create_initial_state(
            seed_snapshot_id=ctx.root,
            seed_dev_score=seed_dev_score,
            seed_dev_eval_id=seed_dev_eval_id,
        )
        if baseline_report is not None:
            items = baseline_report.get("items")
            state["attempted_rollouts"] = len(items) if isinstance(items, Sequence) else len(val_task_ids)

        start_round, saved_state = runtime.import_round("autosaddler")
        if isinstance(saved_state, Mapping) and saved_state.get("candidates"):
            state = dict(saved_state)
            start_iter = int(state.get("completed_iterations", start_round))
        else:
            start_iter = 0

        max_attempts = int(getattr(runtime, "max_attempts", 0) or 0)
        if max_attempts == 0:
            return finalize_selection(
                runtime,
                config,
                state,
                reason="evaluation_only",
                metric=metric,
                direction=direction,
            )

        max_iterations = int(config.get("max_iterations", 6))
        max_rollouts = config.get("max_rollouts")
        stop_reason: str | None = None

        for iteration in range(start_iter, max_iterations):
            # Drain deferred reflections before starting iteration > 0 (exact V2 engine lifecycle)
            if iteration > 0 and state.get("pending_reflections"):
                drain_pending_reflections(runtime, config, state, metric=metric)

            if runtime.stop_reason():
                stop_reason = runtime.stop_reason()
                break
            if (iteration - start_iter) >= max_attempts:
                stop_reason = "attempt_limit"
                break
            if max_rollouts is not None and int(state.get("attempted_rollouts", 0)) >= int(max_rollouts):
                stop_reason = "max_rollouts"
                break

            if hasattr(runtime, "begin_round"):
                runtime.begin_round("autosaddler", iteration)

            batch_case_ids, selection_prov = select_minibatch(
                train_task_ids,
                policy=str(config.get("task_selection", "epoch_shuffled")),
                batch_size=int(config.get("batch_size", 3)),
                seed=run_seed,
                iteration=iteration,
            )
            patch_phase, _transition_k = resolve_patch_phase(
                iteration,
                num_train=len(train_task_ids),
                batch_size=int(config.get("batch_size", 3)),
                capability_phase_iterations=config.get("capability_phase_iterations"),
                capability_phase_epochs=int(config.get("capability_phase_epochs", 1)),
            )

            commit_kwargs = dict(
                iteration=iteration,
                start_iter=start_iter,
                max_iterations=max_iterations,
                max_attempts=max_attempts,
                max_rollouts=max_rollouts,
                stop_reason=stop_reason,
                metric=metric,
            )

            # 2. Evolution Session: select base parent & optional whole-file composition
            try:
                parent_ids, comp_sources, sel_rationale = run_evolution_selection(
                    runtime,
                    config,
                    state,
                    iteration=iteration,
                    patch_phase=patch_phase,
                    batch_case_ids=batch_case_ids,
                    direction=direction,
                )
            except BudgetExhausted:
                stop_reason = runtime.stop_reason() or "budget_exhausted"
                break
            except FAILURES as exc:
                fallback_cid = str(state.get("last_resulting_cid") or "C0")
                _record_aborted_iteration(
                    state,
                    iteration=iteration,
                    batch_case_ids=batch_case_ids,
                    selection_prov=selection_prov,
                    patch_phase=patch_phase,
                    parent_ids=[fallback_cid],
                    comp_sources={},
                    working_parent_cid=fallback_cid,
                    selected_parent_cid=fallback_cid,
                    outcome="evolution_failed",
                    verification_failure=f"evolution selection failed: {exc}",
                )
                _commit_iteration(runtime, config, state, **commit_kwargs)
                continue

            selected_parent_cid = str(parent_ids[0])
            working_parent_cid, working_parent_snap = compose_working_parent(
                runtime,
                state,
                iteration=iteration,
                parent_ids=parent_ids,
                component_sources=comp_sources,
                rationale=sel_rationale,
                max_diff_chars=int(config.get("max_diff_chars", 4000)),
            )

            # 3. Start main patch attempt & evaluate working parent on mini-batch (train_before)
            attempt = f"attempt-{iteration}"
            if not runtime.started(attempt):
                runtime.start(attempt, parent=working_parent_snap, round_number=iteration)

            train_before_id = f"autosaddler:iter-{iteration}:train-before"
            try:
                train_before = runtime.evaluate(
                    train_before_id,
                    working_parent_snap,
                    "train",
                    attempt=attempt,
                    task_ids=batch_case_ids,
                )
            except BudgetExhausted:
                if runtime.terminal(attempt) is None:
                    runtime.fail(attempt, runtime.stop_reason() or "budget_exhausted")
                stop_reason = runtime.stop_reason() or "budget_exhausted"
                break
            except FAILURES as exc:
                if runtime.terminal(attempt) is None:
                    runtime.fail(attempt, f"train_before failed: {exc}")
                _record_aborted_iteration(
                    state,
                    iteration=iteration,
                    batch_case_ids=batch_case_ids,
                    selection_prov=selection_prov,
                    patch_phase=patch_phase,
                    parent_ids=parent_ids,
                    comp_sources=comp_sources,
                    working_parent_cid=working_parent_cid,
                    selected_parent_cid=selected_parent_cid,
                    outcome="train_before_failed",
                    verification_failure=str(exc),
                )
                _commit_iteration(runtime, config, state, **commit_kwargs)
                continue

            if not train_before.get("complete"):
                if runtime.terminal(attempt) is None:
                    runtime.fail(attempt, runtime.stop_reason() or "incomplete_train_before")
                stop_reason = runtime.stop_reason() or "incomplete_train_before"
                break

            if baseline_report is None:
                metric, direction = metric_info(runtime, config, train_before)
                commit_kwargs["metric"] = metric
            record_eval_usage(state, train_before_id, train_before, len(batch_case_ids))

            working_node = (state.get("candidates") or {}).get(working_parent_cid)
            if isinstance(working_node, dict) and not working_node.get("train_eval_id"):
                working_node["train_eval_id"] = train_before_id
            if working_parent_cid == "C0" and not state.get("seed_train_eval_id"):
                state["seed_train_eval_id"] = train_before_id

            fallback_val_id = (
                f"autosaddler:iter-{iteration}:parent-val"
                if (dev_policy == "full_on_accept" and val_task_ids and working_parent_cid != selected_parent_cid)
                else None
            )

            # If all cases in the mini-batch already pass, record no_training_failures (exact V2 behavior)
            if all_cases_passing(
                train_before,
                metric=metric,
                direction=direction,
                pass_threshold=float(config.get("pass_threshold", 1.0)),
            ):
                finish_no_change(
                    runtime,
                    attempt,
                    working_parent_snap,
                    "all mini-batch training cases passed",
                    parent_train_evaluation=train_before_id,
                    fallback_val_eval_id=fallback_val_id,
                )
                state.setdefault("iterations", []).append(
                    {
                        "iteration": iteration,
                        "train_case_ids": list(batch_case_ids),
                        "selection_provenance": selection_prov,
                        "patch_phase": patch_phase,
                        "selection_parent_ids": list(parent_ids),
                        "component_sources": dict(comp_sources),
                        "working_parent_cid": working_parent_cid,
                        "child_cid": None,
                        "train_before_score": extract_metric_value(train_before, metric),
                        "train_after_score": None,
                        "accepted": False,
                        "outcome": "no_training_failures",
                    }
                )
                state["last_resulting_cid"] = selected_parent_cid
                _commit_iteration(runtime, config, state, **commit_kwargs)
                continue

            # 4. Diagnosis-Patch Session: analyst formats directly from kernel-sanitized rollout
            history_summary = build_history_summary(
                state,
                batch_case_ids,
                max_chars=max(2000, int(config.get("max_evidence_chars", 24000)) // 2),
                max_diff_chars=int(config.get("max_diff_chars", 4000)),
            )
            diag_request = DiagnoseInput(
                parent=runtime.view(working_parent_snap),
                rollout=train_before,
                stage_notes={
                    "session_retries": int(config.get("session_retries", 2)),
                    "max_evidence_chars": int(config.get("max_evidence_chars", 24000)),
                    "max_trace_chars": int(config.get("max_trace_chars", 3000)),
                    "primary_metric": metric,
                    "iteration": iteration,
                    "patch_phase": patch_phase,
                    "parent_cid": working_parent_cid,
                    "selection_parent_ids": tuple(parent_ids),
                    "component_sources": dict(comp_sources),
                    "train_case_ids": tuple(batch_case_ids),
                    "editable_paths": tuple(editable_paths(runtime, working_parent_snap)),
                    "history_summary": history_summary,
                    "enforce_steering_scope": bool(config.get("enforce_steering_scope", False)),
                    "steering_forbidden_extensions": tuple(config.get("steering_forbidden_extensions") or (".py",)),
                },
            )
            try:
                diagnosis = runtime.compute(
                    f"{attempt}:diagnose",
                    runtime.operator_spec("diagnose"),
                    request=diag_request,
                    slot="diagnose",
                    role="diagnose",
                )
            except BudgetExhausted:
                if runtime.terminal(attempt) is None:
                    runtime.fail(attempt, runtime.stop_reason() or "budget_exhausted")
                stop_reason = runtime.stop_reason() or "budget_exhausted"
                break
            except FAILURES as exc:
                reason = f"diagnosis session failed: {exc}"
                if runtime.terminal(attempt) is None:
                    runtime.fail(attempt, reason)
                _record_aborted_iteration(
                    state,
                    iteration=iteration,
                    batch_case_ids=batch_case_ids,
                    selection_prov=selection_prov,
                    patch_phase=patch_phase,
                    parent_ids=parent_ids,
                    comp_sources=comp_sources,
                    working_parent_cid=working_parent_cid,
                    selected_parent_cid=selected_parent_cid,
                    outcome="mutation_rejected",
                    verification_failure=reason,
                    train_before_score=extract_metric_value(train_before, metric),
                )
                _commit_iteration(runtime, config, state, **commit_kwargs)
                continue

            diag_plan = decode_json_dict(getattr(diagnosis, "plan", None))

            # 5. Apply structured patch in Optimize stage
            try:
                new_snap, _receipt = runtime.edit(
                    f"{attempt}:optimize",
                    working_parent_snap,
                    runtime.operator_spec("optimize"),
                    request=diagnosis,
                    origin_parent_id=working_parent_snap,
                    slot="optimize",
                )
            except BudgetExhausted:
                if runtime.terminal(attempt) is None:
                    runtime.fail(attempt, runtime.stop_reason() or "budget_exhausted")
                stop_reason = runtime.stop_reason() or "budget_exhausted"
                break
            except FAILURES as exc:
                reason = f"optimize patch failed: {exc}"
                if runtime.terminal(attempt) is None:
                    runtime.fail(attempt, reason)
                _record_aborted_iteration(
                    state,
                    iteration=iteration,
                    batch_case_ids=batch_case_ids,
                    selection_prov=selection_prov,
                    patch_phase=patch_phase,
                    parent_ids=parent_ids,
                    comp_sources=comp_sources,
                    working_parent_cid=working_parent_cid,
                    selected_parent_cid=selected_parent_cid,
                    outcome="mutation_rejected",
                    verification_failure=reason,
                    train_before_score=extract_metric_value(train_before, metric),
                )
                _commit_iteration(runtime, config, state, **commit_kwargs)
                continue

            child_snap = new_snap.snapshot_id if new_snap.snapshot_id != working_parent_snap else None
            if not child_snap:
                reason = "mutation produced no changes"
                finish_no_change(
                    runtime,
                    attempt,
                    working_parent_snap,
                    reason,
                    parent_train_evaluation=train_before_id,
                    fallback_val_eval_id=fallback_val_id,
                )
                _record_aborted_iteration(
                    state,
                    iteration=iteration,
                    batch_case_ids=batch_case_ids,
                    selection_prov=selection_prov,
                    patch_phase=patch_phase,
                    parent_ids=parent_ids,
                    comp_sources=comp_sources,
                    working_parent_cid=working_parent_cid,
                    selected_parent_cid=selected_parent_cid,
                    outcome="mutation_rejected",
                    verification_failure=reason,
                    train_before_score=extract_metric_value(train_before, metric),
                )
                _commit_iteration(runtime, config, state, **commit_kwargs)
                continue

            diff_obj = runtime.state.diff(child_snap, against=working_parent_snap)
            mutation = dict(snapshot_id=child_snap, diff=encode(diff_obj.files))
            runtime.record_candidate(attempt, working_parent_snap, mutation, train_before)

            # 6. Static Verification + CO-RSI Filter stage
            parent_files = snapshot_files(runtime, working_parent_snap)
            child_files = snapshot_files(runtime, child_snap)
            verification = verify_candidate_patch(
                parent_files,
                child_files,
                patch_phase=patch_phase,
                train_case_ids=train_task_ids,
                verify_python_syntax=bool(config.get("verify_python_syntax", True)),
                verify_json_and_hooks=bool(config.get("verify_json_and_hooks", True)),
                enforce_steering_scope=bool(config.get("enforce_steering_scope", False)),
                steering_forbidden_extensions=tuple(config.get("steering_forbidden_extensions") or (".py",)),
                anti_cheating=bool(config.get("anti_cheating", True)),
            )
            if not verification.accepted:
                reason = f"autosaddler static check ({verification.check}) failed: {verification.summary}"
                if runtime.terminal(attempt) is None:
                    runtime.finish_attempt(
                        attempt,
                        "rejected_filter",
                        reason,
                        parent=working_parent_snap,
                        candidate=child_snap,
                    )
                _record_aborted_iteration(
                    state,
                    iteration=iteration,
                    batch_case_ids=batch_case_ids,
                    selection_prov=selection_prov,
                    patch_phase=patch_phase,
                    parent_ids=parent_ids,
                    comp_sources=comp_sources,
                    working_parent_cid=working_parent_cid,
                    selected_parent_cid=selected_parent_cid,
                    outcome="mutation_rejected",
                    verification_failure=reason,
                    train_before_score=extract_metric_value(train_before, metric),
                )
                _commit_iteration(runtime, config, state, **commit_kwargs)
                continue

            try:
                guard = runtime.compute(
                    f"{attempt}:filter",
                    runtime.operator_spec("filter"),
                    request=FilterInput(
                        parent=runtime.view(working_parent_snap),
                        candidate=runtime.view(child_snap),
                        diff=diff_obj,
                        rollout=train_before,
                    ),
                    target_snapshot_id=child_snap,
                    slot="filter",
                    role="filter",
                )
            except BudgetExhausted:
                if runtime.terminal(attempt) is None:
                    runtime.fail(attempt, runtime.stop_reason() or "budget_exhausted")
                stop_reason = runtime.stop_reason() or "budget_exhausted"
                break
            except FAILURES as exc:
                reason = f"filter failed: {exc}"
                if runtime.terminal(attempt) is None:
                    runtime.fail(attempt, reason)
                _record_aborted_iteration(
                    state,
                    iteration=iteration,
                    batch_case_ids=batch_case_ids,
                    selection_prov=selection_prov,
                    patch_phase=patch_phase,
                    parent_ids=parent_ids,
                    comp_sources=comp_sources,
                    working_parent_cid=working_parent_cid,
                    selected_parent_cid=selected_parent_cid,
                    outcome="mutation_rejected",
                    verification_failure=reason,
                    train_before_score=extract_metric_value(train_before, metric),
                )
                _commit_iteration(runtime, config, state, **commit_kwargs)
                continue

            if not guard.accepted:
                reason = f"filter rejected: {guard.reason}"
                if runtime.terminal(attempt) is None:
                    runtime.finish_attempt(
                        attempt,
                        "rejected_filter",
                        reason,
                        parent=working_parent_snap,
                        candidate=child_snap,
                    )
                _record_aborted_iteration(
                    state,
                    iteration=iteration,
                    batch_case_ids=batch_case_ids,
                    selection_prov=selection_prov,
                    patch_phase=patch_phase,
                    parent_ids=parent_ids,
                    comp_sources=comp_sources,
                    working_parent_cid=working_parent_cid,
                    selected_parent_cid=selected_parent_cid,
                    outcome="mutation_rejected",
                    verification_failure=reason,
                    train_before_score=extract_metric_value(train_before, metric),
                )
                _commit_iteration(runtime, config, state, **commit_kwargs)
                continue

            # 7. Re-evaluate child on the SAME mini-batch (train_after) & apply MatchedValidStrictImprovement
            train_after_id = f"autosaddler:iter-{iteration}:train-after"
            try:
                train_after = runtime.evaluate(
                    train_after_id,
                    child_snap,
                    "train",
                    attempt=attempt,
                    task_ids=batch_case_ids,
                )
            except BudgetExhausted:
                if runtime.terminal(attempt) is None:
                    runtime.fail(attempt, runtime.stop_reason() or "budget_exhausted")
                stop_reason = runtime.stop_reason() or "budget_exhausted"
                break
            except FAILURES as exc:
                reason = f"train_after failed: {exc}"
                if runtime.terminal(attempt) is None:
                    runtime.fail(attempt, reason)
                _record_aborted_iteration(
                    state,
                    iteration=iteration,
                    batch_case_ids=batch_case_ids,
                    selection_prov=selection_prov,
                    patch_phase=patch_phase,
                    parent_ids=parent_ids,
                    comp_sources=comp_sources,
                    working_parent_cid=working_parent_cid,
                    selected_parent_cid=selected_parent_cid,
                    outcome="train_after_failed",
                    verification_failure=reason,
                    train_before_score=extract_metric_value(train_before, metric),
                )
                _commit_iteration(runtime, config, state, **commit_kwargs)
                continue

            if not train_after.get("complete"):
                if runtime.terminal(attempt) is None:
                    runtime.fail(attempt, runtime.stop_reason() or "incomplete_train_after")
                stop_reason = runtime.stop_reason() or "incomplete_train_after"
                break

            record_eval_usage(state, train_after_id, train_after, len(batch_case_ids))

            comparison = compare_matched_valid(
                train_before,
                train_after,
                metric=metric,
                direction=direction,
                pass_threshold=float(config.get("pass_threshold", 1.0)),
            )
            changed_units, diff_text, added, removed = compute_diff_summary(
                parent_files,
                child_files,
                max_diff_chars=int(config.get("max_diff_chars", 4000)),
            )

            child_cid = allocate_candidate_id(state)
            child_dev_score: float | None = None
            child_dev_eval_id: str | None = None
            accepted_into_pool = comparison.accepted
            candidate_status = "accepted" if comparison.accepted else "declined"
            acceptance_reason = comparison.reason

            if comparison.accepted:
                if dev_policy == "full_on_accept" and val_task_ids:
                    dev_eval_id = f"autosaddler:iter-{iteration}:val"
                    dev_err: str | None = None
                    try:
                        dev_report = runtime.evaluate(dev_eval_id, child_snap, "val", attempt=attempt)
                    except BudgetExhausted:
                        stop_reason = runtime.stop_reason() or "budget_exhausted"
                        dev_err = stop_reason
                        dev_report = None
                    except FAILURES as exc:
                        dev_err = str(exc)
                        dev_report = None
                    if dev_report is not None and dev_report.get("complete"):
                        child_dev_score = extract_metric_value(dev_report, metric)
                        child_dev_eval_id = dev_eval_id
                        record_eval_usage(state, dev_eval_id, dev_report, len(val_task_ids))
                    else:
                        accepted_into_pool = False
                        candidate_status = "dev_eval_failed"
                        if dev_report is not None and not dev_report.get("complete"):
                            stop_reason = stop_reason or runtime.stop_reason() or "incomplete_development_eval"
                            dev_err = stop_reason
                        acceptance_reason = f"development evaluation failed: {dev_err or 'incomplete'}"
                        if runtime.terminal(attempt) is None:
                            runtime.fail(attempt, acceptance_reason)

                if accepted_into_pool and runtime.terminal(attempt) is None:
                    runtime.retain_update(
                        attempt,
                        working_parent_snap,
                        child_snap,
                        f"AutoSaddler iter {iteration} accepted ({patch_phase}): {comparison.reason}",
                    )
            else:
                if runtime.terminal(attempt) is None:
                    runtime.finish_attempt(
                        attempt,
                        "rejected_gate",
                        f"AutoSaddler iter {iteration} declined: {comparison.reason}",
                        parent=working_parent_snap,
                        candidate=child_snap,
                    )

            child_node = {
                "candidate_id": child_cid,
                "snapshot_id": child_snap,
                "attempt_id": attempt,
                "parent_ids": [working_parent_cid],
                "created_iteration": iteration,
                "kind": "patch",
                "status": candidate_status,
                "changed_units": list(changed_units),
                "diff_text": diff_text,
                "added_lines": added,
                "removed_lines": removed,
                "patch_phase": patch_phase,
                "intent": str(diag_plan.get("intent") or ""),
                "diagnosis": str(diag_plan.get("diagnosis") or ""),
                "expected_effect": str(diag_plan.get("expected_effect") or ""),
                "patch_category": str(diag_plan.get("patch_category") or ""),
                "patch_subtype": str(diag_plan.get("patch_subtype") or ""),
                "train_before_score": comparison.before_score,
                "train_after_score": comparison.after_score,
                "train_eval_id": train_after_id,
                "dev_score": child_dev_score,
                "dev_eval_id": child_dev_eval_id,
            }
            state.setdefault("candidates", {})[child_cid] = child_node
            if accepted_into_pool and child_cid not in state.get("accepted_candidate_ids", ()):
                state.setdefault("accepted_candidate_ids", []).append(child_cid)

            parent_node = (state.get("candidates") or {}).get(selected_parent_cid) or {}
            parent_dev_score = parent_node.get("dev_score")

            state.setdefault("iterations", []).append(
                {
                    "iteration": iteration,
                    "train_case_ids": list(batch_case_ids),
                    "selection_provenance": selection_prov,
                    "patch_phase": patch_phase,
                    "selection_parent_ids": list(parent_ids),
                    "component_sources": dict(comp_sources),
                    "selection_rationale": sel_rationale,
                    "working_parent_cid": working_parent_cid,
                    "child_cid": child_cid,
                    "train_before_score": comparison.before_score,
                    "train_after_score": comparison.after_score,
                    "train_before_case_scores": dict(comparison.before_case_scores),
                    "train_after_case_scores": dict(comparison.after_case_scores),
                    "case_outcomes": dict(comparison.case_outcomes),
                    "accepted": accepted_into_pool,
                    "acceptance_reason": acceptance_reason,
                    "dev_score": child_dev_score,
                    "outcome": candidate_status,
                }
            )

            # 8. Schedule deferred Reflection Session (drained before next iteration or final commit)
            if bool(config.get("enable_reflection", True)):
                state.setdefault("pending_reflections", []).append(
                    {
                        "owning_iteration": iteration,
                        "patch_phase": patch_phase,
                        "parent_cid": working_parent_cid,
                        "selected_parent_cid": selected_parent_cid,
                        "child_cid": child_cid,
                        "child_snapshot_id": child_snap,
                        "train_case_ids": list(batch_case_ids),
                        "train_before_eval_id": train_before_id,
                        "train_after_eval_id": train_after_id,
                        "before_score": comparison.before_score,
                        "after_score": comparison.after_score,
                        "accepted": accepted_into_pool,
                        "acceptance_reason": acceptance_reason,
                        "case_outcomes": dict(comparison.case_outcomes),
                        "parent_dev_score": parent_dev_score,
                        "child_dev_score": child_dev_score,
                        "diagnosis": str(diag_plan.get("diagnosis") or ""),
                        "intent": str(diag_plan.get("intent") or ""),
                        "changed_units": list(changed_units),
                        "diff_text": diff_text,
                    }
                )

            state["last_resulting_cid"] = child_cid if accepted_into_pool else selected_parent_cid
            commit_kwargs["stop_reason"] = stop_reason
            _commit_iteration(runtime, config, state, **commit_kwargs)

            if stop_reason is not None:
                break

        # Safety drain if loop exited at boundary before next iteration ran
        if state.get("pending_reflections") and not runtime.stop_reason():
            drain_pending_reflections(runtime, config, state, metric=metric)

        final_reason = stop_reason or runtime.stop_reason() or "max_iterations"
        return finalize_selection(
            runtime,
            config,
            state,
            reason=final_reason,
            metric=metric,
            direction=direction,
        )


Orchestrator = AutoSaddlerOrchestrator
