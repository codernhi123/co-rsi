# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Meta-Harness outer-loop orchestrator for CO-RSI."""

import random

from corsi.algorithm.meta_harness.config import normalize_config, prepare, validate_loop
from corsi.algorithm.meta_harness.experience_fs import (
    build_experience_payload,
    build_post_eval_report,
    extract_candidate_evaluation,
)
from corsi.algorithm.meta_harness.pareto import (
    build_frontier_document,
    compute_pareto_frontier,
    normalized_score,
)
from corsi.contracts.models import DiagnoseInput, EditTask, FilterInput
from corsi.kernel.batching import FAILURES
from corsi.kernel.dispatch.worker import encode
from corsi.orchestration.context import runtime_max_attempts, runtime_seed
from corsi.substrate.metering.llm_meter import BudgetExhausted

__all__ = ["Orchestrator", "normalize_config", "prepare", "validate_loop"]
configurable_operators = ("diagnose", "optimize", "filter")
fixed_operators = {}
RETIRES_ORCHESTRATOR_SEED = True


def _run_parallel_jobs(runtime, jobs, max_workers, submitter):
    """Execute logical jobs with bounded concurrency using submit_* and wait_any."""
    if not jobs:
        return {}
    limit = max(1, max_workers)
    queue = list(jobs)
    in_flight = {}
    results = {}
    while queue or in_flight:
        while queue and len(in_flight) < limit:
            job_id, payload = queue.pop(0)
            handle = submitter(job_id, payload)
            in_flight[handle] = job_id
        if not in_flight:
            break
        finished = runtime.wait_any(set(in_flight))
        job_id = in_flight.pop(finished)
        outcome = finished.result()
        results[job_id] = outcome
    return results


def _choose_parent_entry(archive, *, direction, pareto_mode, policy, rng, slot_index):
    """Choose the workspace starting snapshot while exposing all history in the experience FS."""
    if not archive:
        raise ValueError("Meta-Harness archive cannot be empty")
    if policy == "root":
        return archive[0]
    if policy == "latest":
        return archive[-1]
    pareto = compute_pareto_frontier(archive, direction=direction, mode=pareto_mode)
    if not pareto:
        return archive[0]
    if policy == "pareto_sample":
        if len(pareto) > 1 and slot_index <= len(pareto):
            return pareto[(slot_index - 1) % len(pareto)]
        return rng.choice(pareto)
    return pareto[0]


def _read_proposal_meta(runtime, attempt, parent_name):
    """Load recorded proposal metadata from optimize or diagnose artifacts."""
    for stage in ("optimize", "diagnose"):
        meta = runtime.artifact(f"{attempt}:{stage}", "meta-harness-proposal", max_bytes=65536)
        if isinstance(meta, dict):
            return dict(
                hypothesis=str(meta.get("hypothesis") or "").strip(),
                axis=str(meta.get("axis") or "exploitation").strip(),
                base_candidate=str(meta.get("base_candidate") or parent_name).strip(),
                changes=str(meta.get("changes") or "").strip(),
                components=list(meta.get("components") or ()),
                post_eval_takeaway=str(meta.get("post_eval_takeaway") or "").strip(),
            )
    return dict(
        hypothesis="",
        axis="exploitation",
        base_candidate=parent_name,
        changes="",
        components=[],
        post_eval_takeaway="",
    )


def _select_smoke_tasks(train_tasks, count, seed):
    """Deterministically select a Train task subset for optional candidate smoke testing."""
    if count <= 0 or count >= len(train_tasks):
        return tuple(train_tasks)
    rng = random.Random(seed)
    chosen = list(train_tasks)
    rng.shuffle(chosen)
    return tuple(sorted(chosen[:count]))


def _collect_slot_outcomes(outcomes, iteration, k):
    """Collect non-None slot outcomes in deterministic slot order."""
    ordered = []
    for slot in range(1, k + 1):
        entry = outcomes.get(f"attempt-{iteration}-{slot}")
        if entry is not None:
            ordered.append(entry)
    return ordered


def _run_iteration_slots(runtime, config, iteration, archive, experience_payload, train_tasks, direction, rng):
    """Propose, validate, smoke-test, and evaluate k candidates for one Meta-Harness iteration."""
    k = config["candidates_per_iteration"]
    max_workers = min(config["max_workers"], max(1, k))
    metric = runtime.config["primary_metric"]
    recent_axes = [row.get("axis", "") for row in experience_payload.get("evolution_summary", ()) if row.get("axis")]

    outcomes = {}
    pending = []
    for slot in range(1, k + 1):
        attempt = f"attempt-{iteration}-{slot}"
        saved = runtime.load_record(f"mh:{attempt}:outcome")
        if saved is not None:
            outcomes[attempt] = saved
            continue
        parent_entry = _choose_parent_entry(
            archive,
            direction=direction,
            pareto_mode=config["pareto_mode"],
            policy=config["parent_selection"],
            rng=rng,
            slot_index=slot,
        )
        pending.append(dict(attempt=attempt, slot=slot, parent_entry=parent_entry))

    if not pending:
        return _collect_slot_outcomes(outcomes, iteration, k)

    # Start attempts and prepare stage inputs
    stage_items = []
    for item in pending:
        if runtime.stop_reason():
            return None
        attempt = item["attempt"]
        parent_entry = item["parent_entry"]
        parent_id = parent_entry["snapshot_id"]
        parent_report = runtime.evaluation_report(parent_entry["train_eval_id"])
        runtime.start(attempt, parent=parent_id)
        raw_max = getattr(runtime, "max_attempts", 0)
        slot_inputs = dict(
            experience=experience_payload,
            iteration=iteration,
            max_iterations=raw_max if isinstance(raw_max, int) else 0,
            slot_index=item["slot"],
            candidates_per_iteration=k,
            recent_axes=recent_axes,
            domain_profile=config["domain_profile"],
            proposer_info_mode=config["proposer_info_mode"],
            pareto_mode=config["pareto_mode"],
            primary_metric=metric,
            direction=direction,
            parent_name=parent_entry["name"],
            anti_parameter_tuning=config["anti_parameter_tuning"],
            anti_overfitting=config["anti_overfitting"],
            diagnose_max_attempts=config["diagnose_max_attempts"],
        )
        stage_items.append(
            dict(
                attempt=attempt,
                slot=item["slot"],
                name=f"iter{iteration}_slot{item['slot']}",
                parent_entry=parent_entry,
                parent_id=parent_id,
                parent_report=parent_report,
                slot_inputs=slot_inputs,
            )
        )

    # 1. Diagnose
    diagnosed = []
    if max_workers <= 1 or len(stage_items) == 1:
        for item in stage_items:
            if runtime.stop_reason():
                return None
            try:
                diag = runtime.compute(
                    f"{item['attempt']}:diagnose",
                    runtime.operator_spec("diagnose"),
                    request=DiagnoseInput(
                        parent=runtime.view(item["parent_id"]),
                        rollout=item["parent_report"],
                        stage_notes=dict(item["slot_inputs"]),
                    ),
                    slot="diagnose",
                    role="diagnose",
                )
            except FAILURES as exc:
                runtime.fail(item["attempt"], str(exc))
                outcomes[item["attempt"]] = _save_outcome(
                    runtime, item["attempt"], item["name"], item["parent_id"], "failed", str(exc)
                )
                continue
            item["diagnosis"] = diag
            diagnosed.append(item)
    else:
        diag_results = _run_parallel_jobs(
            runtime,
            [(item["attempt"], item) for item in stage_items],
            max_workers,
            lambda attempt, item: runtime.submit_compute(
                f"{attempt}:diagnose",
                runtime.operator_spec("diagnose"),
                request=DiagnoseInput(
                    parent=runtime.view(item["parent_id"]),
                    rollout=item["parent_report"],
                    stage_notes=dict(item["slot_inputs"]),
                ),
                slot="diagnose",
                role="diagnose",
            ),
        )
        for item in stage_items:
            res = diag_results[item["attempt"]]
            if res.failed:
                if isinstance(res.error, BudgetExhausted):
                    raise res.error
                runtime.fail(item["attempt"], str(res.error))
                outcomes[item["attempt"]] = _save_outcome(
                    runtime, item["attempt"], item["name"], item["parent_id"], "failed", str(res.error)
                )
                continue
            item["diagnosis"] = res.value
            diagnosed.append(item)

    # 2. Optimize
    opt_spec = runtime.operator_spec("optimize")
    use_edit_task = (
        opt_spec.get("name") == "MetaHarnessAgenticProposer"
        or opt_spec.get("use") == "meta_harness_agentic_proposer"
    )
    mutated = []
    if max_workers <= 1 or len(diagnosed) == 1:
        for item in diagnosed:
            if runtime.stop_reason():
                return None
            edit_req = (
                EditTask(
                    instruction=item["diagnosis"].plan or item["diagnosis"].summary,
                    stage_notes=dict(item["slot_inputs"]),
                )
                if use_edit_task
                else item["diagnosis"]
            )
            try:
                new_snap, _receipt = runtime.edit(
                    f"{item['attempt']}:optimize",
                    item["parent_id"],
                    opt_spec,
                    request=edit_req,
                    origin_parent_id=item["parent_id"],
                    slot="optimize",
                )
            except FAILURES as exc:
                runtime.fail(item["attempt"], str(exc))
                outcomes[item["attempt"]] = _save_outcome(
                    runtime, item["attempt"], item["name"], item["parent_id"], "failed", str(exc)
                )
                continue
            item["new_snap"] = new_snap
            mutated.append(item)
    else:
        opt_results = _run_parallel_jobs(
            runtime,
            [(item["attempt"], item) for item in diagnosed],
            max_workers,
            lambda attempt, item: runtime.submit_edit(
                f"{attempt}:optimize",
                item["parent_id"],
                opt_spec,
                request=(
                    EditTask(
                        instruction=item["diagnosis"].plan or item["diagnosis"].summary,
                        stage_notes=dict(item["slot_inputs"]),
                    )
                    if use_edit_task
                    else item["diagnosis"]
                ),
                origin_parent_id=item["parent_id"],
                slot="optimize",
            ),
        )
        for item in diagnosed:
            res = opt_results[item["attempt"]]
            if res.failed:
                if isinstance(res.error, BudgetExhausted):
                    raise res.error
                runtime.fail(item["attempt"], str(res.error))
                outcomes[item["attempt"]] = _save_outcome(
                    runtime, item["attempt"], item["name"], item["parent_id"], "failed", str(res.error)
                )
                continue
            item["new_snap"] = res.value[0]
            mutated.append(item)

    # 3. Record candidate + Filter validation
    filtered = []
    for item in mutated:
        if runtime.stop_reason():
            return None
        attempt = item["attempt"]
        new_snap = item["new_snap"]
        candidate_id = new_snap.snapshot_id if new_snap.snapshot_id != item["parent_id"] else None
        if candidate_id is None:
            runtime.finish_attempt(attempt, "no_change", "No actual diff", parent=item["parent_id"])
            outcomes[attempt] = _save_outcome(
                runtime, attempt, item["name"], item["parent_id"], "no_change", "No actual diff"
            )
            continue
        item["candidate_id"] = candidate_id
        diff_obj = runtime.state.diff(candidate_id, against=item["parent_id"])
        mutation = dict(snapshot_id=candidate_id, diff=encode(diff_obj.files))
        runtime.record_candidate(attempt, item["parent_id"], mutation, item["parent_report"])
        try:
            check = runtime.compute(
                f"{attempt}:filter",
                runtime.operator_spec("filter"),
                request=FilterInput(
                    parent=runtime.view(item["parent_id"]),
                    candidate=runtime.view(candidate_id),
                    diff=diff_obj,
                    rollout=item["parent_report"],
                ),
                target_snapshot_id=candidate_id,
                slot="filter",
                role="filter",
            )
        except FAILURES as exc:
            runtime.fail(attempt, str(exc))
            outcomes[attempt] = _save_outcome(
                runtime, attempt, item["name"], item["parent_id"], "failed", str(exc), candidate_id=candidate_id
            )
            continue
        if not check.accepted:
            runtime.finish_attempt(
                attempt, "rejected_filter", check.reason, parent=item["parent_id"], candidate=candidate_id
            )
            outcomes[attempt] = _save_outcome(
                runtime,
                attempt,
                item["name"],
                item["parent_id"],
                "rejected_filter",
                check.reason,
                candidate_id=candidate_id,
            )
            continue
        filtered.append(item)

    # 4. Optional Smoke Test on a deterministic Train subset
    ready_for_full = []
    smoke_size = config["smoke_eval_size"]
    if smoke_size > 0 and filtered:
        run_seed = (getattr(runtime, "config", None) or {}).get("run_seed", 0)
        smoke_tasks = _select_smoke_tasks(
            train_tasks, smoke_size, config.get("seed", run_seed) + iteration * 131
        )
        smoke_reports = _evaluate_batch(
            runtime, filtered, max_workers, suffix="smoke", task_ids=smoke_tasks
        )
        for item in filtered:
            attempt = item["attempt"]
            res = smoke_reports[attempt]
            if res.failed:
                if isinstance(res.error, BudgetExhausted):
                    raise res.error
                runtime.fail(attempt, str(res.error))
                outcomes[attempt] = _save_outcome(
                    runtime,
                    attempt,
                    item["name"],
                    item["parent_id"],
                    "failed",
                    f"smoke_failed: {res.error}",
                    candidate_id=item["candidate_id"],
                )
                continue
            smoke_report = res.value
            if not smoke_report["complete"]:
                return None
            stats = extract_candidate_evaluation(
                runtime,
                smoke_report,
                max_traces=config["max_traces_per_candidate"],
                max_trace_chars=config["max_trace_chars"],
            )
            if stats["non_empty_count"] < config["smoke_min_non_empty"]:
                reason = (
                    f"smoke_empty_output: non_empty={stats['non_empty_count']} "
                    f"< min={config['smoke_min_non_empty']}"
                )
                runtime.finish_attempt(
                    attempt,
                    "rejected_filter",
                    reason,
                    parent=item["parent_id"],
                    candidate=item["candidate_id"],
                )
                outcomes[attempt] = _save_outcome(
                    runtime,
                    attempt,
                    item["name"],
                    item["parent_id"],
                    "rejected_filter",
                    reason,
                    candidate_id=item["candidate_id"],
                )
                continue
            ready_for_full.append(item)
    else:
        ready_for_full = filtered

    # 5. Full Search-Set (Train) Evaluation
    if ready_for_full:
        full_reports = _evaluate_batch(
            runtime, ready_for_full, max_workers, suffix="full", task_ids=None
        )
        for item in ready_for_full:
            attempt = item["attempt"]
            res = full_reports[attempt]
            if res.failed:
                if isinstance(res.error, BudgetExhausted):
                    raise res.error
                runtime.fail(attempt, str(res.error))
                outcomes[attempt] = _save_outcome(
                    runtime,
                    attempt,
                    item["name"],
                    item["parent_id"],
                    "failed",
                    str(res.error),
                    candidate_id=item["candidate_id"],
                )
                continue
            report = res.value
            if not report["complete"]:
                return None
            stats = extract_candidate_evaluation(
                runtime,
                report,
                max_traces=config["max_traces_per_candidate"],
                max_trace_chars=config["max_trace_chars"],
            )
            proposal_meta = _read_proposal_meta(runtime, attempt, item["parent_entry"]["name"])
            eval_id = f"{attempt}:train:full"
            runtime.retain_update(
                attempt,
                item["parent_id"],
                item["candidate_id"],
                f"Meta-Harness evaluated candidate (train score={stats['score']:.4f})",
            )
            outcome = dict(
                attempt=attempt,
                name=item["name"],
                parent_id=item["parent_id"],
                candidate_id=item["candidate_id"],
                status="evaluated",
                reason="evaluated",
                train_eval_id=eval_id,
                score=stats["score"],
                avg_cost=stats["avg_cost"],
                submitted=stats["submitted"],
                non_empty_count=stats["non_empty_count"],
                per_task=stats["per_task"],
                traces=stats["traces"],
                hypothesis=proposal_meta["hypothesis"],
                axis=proposal_meta["axis"],
                base_candidate=proposal_meta["base_candidate"],
                changes=proposal_meta["changes"],
                components=proposal_meta["components"],
                post_eval_takeaway=proposal_meta["post_eval_takeaway"],
            )
            runtime.record(f"mh:{attempt}:outcome", outcome)
            outcomes[attempt] = outcome

    return _collect_slot_outcomes(outcomes, iteration, k)


def _evaluate_batch(runtime, items, max_workers, *, suffix, task_ids):
    """Evaluate a batch of candidates on Train sequentially or concurrently."""
    from corsi.orchestration.runtime import CallResult

    if max_workers <= 1 or len(items) == 1:
        results = {}
        for item in items:
            attempt = item["attempt"]
            key = f"{attempt}:train:{suffix}"
            try:
                report = runtime.evaluate(
                    key, item["candidate_id"], "train", attempt=attempt, task_ids=task_ids
                )
                results[attempt] = CallResult(key, value=report)
            except BudgetExhausted as exc:
                results[attempt] = CallResult(key, error=exc)
            except FAILURES as exc:
                results[attempt] = CallResult(key, error=exc)
        return results
    return _run_parallel_jobs(
        runtime,
        [(item["attempt"], item) for item in items],
        max_workers,
        lambda attempt, item: runtime.submit_evaluation(
            f"{attempt}:train:{suffix}",
            item["candidate_id"],
            "train",
            attempt=attempt,
            task_ids=task_ids,
        ),
    )


def _save_outcome(runtime, attempt, name, parent_id, status, reason, *, candidate_id=None):
    outcome = dict(
        attempt=attempt,
        name=name,
        parent_id=parent_id,
        candidate_id=candidate_id,
        status=status,
        reason=reason,
    )
    runtime.record(f"mh:{attempt}:outcome", outcome)
    return outcome


def _select_final_on_validation(runtime, root, archive, config, direction):
    """Evaluate root and Pareto frontier candidates on held-out Validation and pick winner."""
    pareto = compute_pareto_frontier(archive, direction=direction, mode=config["pareto_mode"])
    ordered_ids = []
    for entry in pareto:
        if entry["snapshot_id"] not in ordered_ids:
            ordered_ids.append(entry["snapshot_id"])
    # Fill remaining validation budget with top-ranked non-pareto candidates if space remains
    ranked = sorted(
        archive,
        key=lambda item: (
            -normalized_score(item["score"], direction),
            float(item.get("avg_cost", 0.0)),
            item["snapshot_id"],
        ),
    )
    for entry in ranked:
        if len(ordered_ids) >= config["max_val_candidates"]:
            break
        if entry["snapshot_id"] not in ordered_ids:
            ordered_ids.append(entry["snapshot_id"])
    candidate_ids = ordered_ids[: config["max_val_candidates"]]
    if root not in candidate_ids:
        if len(candidate_ids) < config["max_val_candidates"]:
            candidate_ids.append(root)
        else:
            candidate_ids[-1] = root

    val_entries = []
    for sid in candidate_ids:
        if runtime.stop_reason():
            break
        eid = f"mh:val:{sid}"
        try:
            report = runtime.evaluate(eid, sid, "val")
        except BudgetExhausted:
            break
        except FAILURES:
            continue
        if not report["complete"]:
            break
        stats = extract_candidate_evaluation(runtime, report, max_traces=1, max_trace_chars=200)
        val_entries.append(
            dict(
                snapshot_id=sid,
                eval_id=eid,
                score=stats["score"],
                avg_cost=stats["avg_cost"],
            )
        )

    if not val_entries:
        return root, None, []

    if config["val_selection_rule"] == "pareto_best_score":
        pool = compute_pareto_frontier(val_entries, direction=direction, mode=config["pareto_mode"])
    else:
        pool = val_entries

    winner = sorted(
        pool,
        key=lambda item: (
            -normalized_score(item["score"], direction),
            float(item.get("avg_cost", 0.0)),
            item["snapshot_id"],
        ),
    )[0]
    return winner["snapshot_id"], winner["eval_id"], val_entries


class MetaHarnessOrchestrator:
    """Meta-Harness outer-loop search over full harness code and execution traces."""

    @staticmethod
    def run(ctx):
        runtime = ctx.runtime
        config = normalize_config(dict(ctx.config))
        if runtime.config["primary_metric"] is None:
            raise ValueError("Meta-Harness requires a declared primary metric")

        train_tasks = tuple(task.task_id for task in runtime.tasks if task.split == "train")
        baseline = runtime.evaluate("mh:baseline:train", ctx.root, "train")
        if not baseline["complete"]:
            return runtime.finish_selected(runtime.stop_reason() or "baseline_failed", [], None)

        base_stats = extract_candidate_evaluation(
            runtime,
            baseline,
            max_traces=config["max_traces_per_candidate"],
            max_trace_chars=config["max_trace_chars"],
        )
        direction = base_stats["direction"]

        root_entry = dict(
            name="baseline_root",
            snapshot_id=ctx.root,
            parent_id=None,
            iteration=0,
            train_eval_id="mh:baseline:train",
            score=base_stats["score"],
            avg_cost=base_stats["avg_cost"],
            submitted=base_stats["submitted"],
            non_empty_count=base_stats["non_empty_count"],
            per_task=base_stats["per_task"],
            traces=base_stats["traces"],
            hypothesis="Initial baseline harness.",
            axis="baseline",
            base_candidate="baseline_root",
            changes="",
            components=["baseline"],
        )

        archive = [root_entry]
        summary_rows = []
        post_eval_reports = {}
        versions = [ctx.root]

        start, saved_state = runtime.import_round("meta_harness")
        if saved_state:
            archive = list(saved_state["archive"])
            summary_rows = list(saved_state["summary_rows"])
            post_eval_reports = dict(saved_state["post_eval_reports"])
            versions = list(saved_state["versions"])

        completed_iterations = start
        stop_reason = None

        max_iters = runtime_max_attempts(runtime) or 0
        for iteration in range(start + 1, max_iters + 1):
            if runtime.stop_reason():
                stop_reason = runtime.stop_reason()
                break

            frontier_before = build_frontier_document(
                archive, direction=direction, mode=config["pareto_mode"]
            )
            best_before = (frontier_before.get("_best") or {}).get("score")

            experience_payload = build_experience_payload(
                runtime,
                archive,
                summary_rows,
                post_eval_reports,
                direction=direction,
                pareto_mode=config["pareto_mode"],
                info_mode=config["proposer_info_mode"],
            )
            rng = random.Random(runtime_seed(runtime, config) + iteration * 997)

            try:
                outcomes = _run_iteration_slots(
                    runtime,
                    config,
                    iteration,
                    archive,
                    experience_payload,
                    train_tasks,
                    direction,
                    rng,
                )
            except BudgetExhausted as exc:
                stop_reason = str(exc)
                break

            if outcomes is None:
                stop_reason = runtime.stop_reason() or "interrupted"
                break

            takeaway = ""
            for outcome in outcomes:
                if outcome.get("status") == "evaluated":
                    entry = dict(
                        name=outcome["name"],
                        snapshot_id=outcome["candidate_id"],
                        parent_id=outcome["parent_id"],
                        iteration=iteration,
                        train_eval_id=outcome["train_eval_id"],
                        score=outcome["score"],
                        avg_cost=outcome["avg_cost"],
                        submitted=outcome["submitted"],
                        non_empty_count=outcome["non_empty_count"],
                        per_task=outcome["per_task"],
                        traces=outcome["traces"],
                        hypothesis=outcome.get("hypothesis", ""),
                        axis=outcome.get("axis", "exploitation"),
                        base_candidate=outcome.get("base_candidate", ""),
                        changes=outcome.get("changes", ""),
                        components=outcome.get("components", []),
                    )
                    archive.append(entry)
                    if entry["snapshot_id"] not in versions:
                        versions.append(entry["snapshot_id"])
                    if not takeaway and outcome.get("post_eval_takeaway"):
                        takeaway = outcome["post_eval_takeaway"]

                delta = None
                if outcome.get("status") == "evaluated" and best_before is not None:
                    delta = round(float(outcome["score"]) - float(best_before), 6)
                summary_rows.append(
                    dict(
                        iteration=iteration,
                        candidate=outcome["name"],
                        snapshot_id=outcome.get("candidate_id"),
                        parent_id=outcome.get("parent_id"),
                        status=outcome["status"],
                        score=outcome.get("score"),
                        avg_cost=outcome.get("avg_cost"),
                        delta=delta,
                        axis=outcome.get("axis", "?"),
                        hypothesis=outcome.get("hypothesis", ""),
                        changes=outcome.get("changes", ""),
                        components=outcome.get("components", []),
                        reason=outcome.get("reason", ""),
                    )
                )

            frontier_after = build_frontier_document(
                archive, direction=direction, mode=config["pareto_mode"]
            )
            best_after = (frontier_after.get("_best") or {}).get("score")
            if config["enable_post_eval_reports"]:
                post_eval_reports[f"iter_{iteration:03d}"] = build_post_eval_report(
                    iteration,
                    best_before=best_before,
                    best_after=best_after,
                    outcomes=outcomes,
                    takeaway=takeaway,
                )

            completed_iterations = iteration
            runtime.commit_round(
                "meta_harness",
                iteration,
                dict(
                    archive=archive,
                    summary_rows=summary_rows,
                    post_eval_reports=post_eval_reports,
                    versions=versions,
                ),
                versions,
            )
            runtime.checkpoint("meta_harness:round-committed")

        winner_id, winner_eval_id, val_entries = _select_final_on_validation(
            runtime, ctx.root, archive, config, direction
        )
        final_frontier = build_frontier_document(
            archive, direction=direction, mode=config["pareto_mode"]
        )
        final_reason = stop_reason or runtime.stop_reason() or "max_iterations"
        return runtime.finish_selected(
            final_reason,
            versions,
            winner_id,
            selected_evaluation=winner_eval_id,
            search=dict(
                algorithm="meta_harness",
                completed_iterations=completed_iterations,
                archive_size=len(archive),
                pareto_frontier=final_frontier.get("_pareto", []),
                best_train=final_frontier.get("_best"),
                validation_candidates=val_entries,
            ),
        )


Orchestrator = MetaHarnessOrchestrator
