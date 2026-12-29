# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Darwin Gödel Machine (DGM) open-ended evolution orchestrator for CO-RSI."""

import difflib
import json
import random

from corsi.adapters.worker.agent import CandidateWorkerError
from corsi.algorithm.dgm.config import normalize_config, prepare, staged_task_subsets, validate_loop
from corsi.algorithm.dgm.operators import choose_entry, choose_parents
from corsi.contracts.models import DiagnoseInput, FilterInput
from corsi.kernel.batching import FAILURES
from corsi.kernel.dispatch.worker import encode
from corsi.kernel.evaluation.evaluator import operator_feedback
from corsi.orchestration.context import runtime_seed
from corsi.substrate.metering.llm_meter import BudgetExhausted

_BRANCH_FAILURES = FAILURES + (CandidateWorkerError,)


def _is_candidate_worker_error(exc):
    """Return True only when a branch failure originated from CandidateWorkerError."""
    if isinstance(exc, CandidateWorkerError):
        return True
    result = getattr(exc, "result", None)
    if isinstance(result, dict):
        if result.get("failure_kind") == "CandidateWorkerError":
            return True
        if "CandidateWorkerError" in str(result.get("reason", "")):
            return True
    return "CandidateWorkerError" in str(exc)

__all__ = ["Orchestrator", "normalize_config", "prepare", "validate_loop"]
configurable_operators = ("diagnose", "optimize", "filter")
fixed_operators = {}
RETIRES_ORCHESTRATOR_SEED = True


def _primary_score(runtime, report):
    metric = runtime.config["primary_metric"]
    return float(report["metrics"][metric])


def _is_better(score_a, score_b, direction):
    return score_a > score_b if direction == "maximize" else score_a < score_b


def _snapshot_diff(runtime, base_id, target_id):
    """Compute unified diff across visible UTF-8 workspace files between two snapshots."""
    base_files = runtime.view(base_id).files
    target_files = runtime.view(target_id).files
    diffs = []
    for path in sorted(set(base_files) | set(target_files)):
        old_raw = base_files.get(path, b"")
        new_raw = target_files.get(path, b"")
        if old_raw == new_raw:
            continue
        try:
            old_lines = old_raw.decode("utf-8").splitlines(keepends=True)
            new_lines = new_raw.decode("utf-8").splitlines(keepends=True)
        except UnicodeDecodeError:
            continue
        patch = "".join(difflib.unified_diff(old_lines, new_lines, fromfile=f"a/{path}", tofile=f"b/{path}"))
        if patch:
            diffs.append(patch)
    return "\n".join(diffs)


def _ancestor_patches(runtime, by_id, snapshot_id):
    """Collect ordered unified diffs from root to snapshot_id, mirroring DGM's get_model_patch_paths."""
    chain = []
    current = snapshot_id
    while current is not None:
        node = by_id.get(current)
        if node is None or node.get("parent_id") is None:
            break
        chain.append((node["parent_id"], current))
        current = node["parent_id"]
    chain.reverse()
    patches = []
    for base_id, child_id in chain:
        diff_text = _snapshot_diff(runtime, base_id, child_id)
        if diff_text:
            patches.append(diff_text)
    return patches


def _extract_outcome_stats(runtime, reports):
    """Aggregate resolved, unresolved, empty-output and context-length error facts across Train tiers."""
    metric = runtime.config["primary_metric"]
    resolved, unresolved, empty = [], [], []
    has_ctx_err = False
    weighted_sum = 0.0
    total_items = 0
    direction = "maximize"
    for report in reports:
        direction = report["conditions"]["metrics"][metric]["direction"]
        feedback = operator_feedback(report)
        items = feedback.get("items", ())
        for item in items:
            task_id = item["task_id"]
            total_items += 1
            score = float(item.get("scores", {}).get(metric, 0.0))
            weighted_sum += score
            empty_output = True
            for call in item.get("calls", ()):
                if call.get("stage") != "execute":
                    continue
                output = call.get("result", {}).get("output")
                if isinstance(output, dict):
                    answer = str(output.get("answer") or "").strip()
                    error = str(output.get("error") or "")
                    if answer or output.get("result_artifacts"):
                        empty_output = False
                    if "too long" in error.lower() or "context length" in error.lower():
                        has_ctx_err = True
            is_resolved = score > 0.0 if direction == "maximize" else score <= 0.0
            if empty_output and item.get("status") != "graded":
                empty.append(task_id)
            elif is_resolved:
                resolved.append(task_id)
            elif empty_output:
                empty.append(task_id)
            else:
                unresolved.append(task_id)
    avg_score = weighted_sum / total_items if total_items > 0 else 0.0
    return dict(
        score=avg_score,
        direction=direction,
        submitted=total_items,
        resolved_ids=resolved,
        unresolved_ids=unresolved,
        empty_ids=empty,
        has_context_length_error=has_ctx_err,
    )


def _is_compiled(stats, min_issues):
    """Mirror DGM's is_compiled_self_improve: non-empty output and minimum evaluated count."""
    non_empty = len(stats["resolved_ids"]) + len(stats["unresolved_ids"])
    return stats["submitted"] >= min_issues and non_empty > 0


def _full_eval_threshold(archive, initial_score, total_train_count, min_threshold):
    """Mirror DGM's get_full_eval_threshold: second-highest full-eval score, floored at min_threshold."""
    scores = [initial_score]
    for node in archive:
        if node.get("submitted", 0) >= total_train_count * 0.9:
            scores.append(node["score"])
    ordered = sorted(scores, reverse=True)
    second = ordered[1] if len(ordered) > 1 else ordered[0]
    return max(second, min_threshold)


def _should_admit(stats, initial_score, method, noise_leeway):
    if method == "keep_all":
        return True
    return stats["score"] >= initial_score - noise_leeway


def _run_parallel_jobs(runtime, jobs, max_workers, submitter):
    """Run logical jobs with bounded concurrency using submit_* and wait_any, preserving deterministic output."""
    results, _ = _run_parallel_jobs_settled(runtime, jobs, max_workers, submitter, settle_failures=False)
    return results


def _run_parallel_jobs_settled(runtime, jobs, max_workers, submitter, *, settle_failures=True):
    """Run logical jobs concurrently, optionally collecting per-branch business failures."""
    if not jobs:
        return {}, {}
    limit = max(1, max_workers)
    queue = list(jobs)
    in_flight = {}
    results = {}
    errors = {}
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
        if outcome.failed:
            if settle_failures and isinstance(outcome.error, _BRANCH_FAILURES):
                errors[job_id] = outcome.error
                continue
            raise outcome.error
        results[job_id] = outcome.value
    return results, errors


def _run_eval_jobs(runtime, items, max_workers, *, stage_suffix, task_ids):
    """Evaluate candidate items sequentially when workers==1 or single item, else concurrently."""
    if not items:
        return {}
    if max_workers <= 1 or len(items) == 1:
        return {
            item["attempt"]: runtime.evaluate(
                f"{item['attempt']}:train:{stage_suffix}",
                item["candidate_id"],
                "train",
                attempt=item["attempt"],
                task_ids=task_ids,
            )
            for item in items
        }
    return _run_parallel_jobs(
        runtime,
        [(item["attempt"], item) for item in items],
        max_workers,
        lambda attempt, item: runtime.submit_evaluation(
            f"{attempt}:train:{stage_suffix}", item["candidate_id"], "train", attempt=attempt, task_ids=task_ids
        ),
    )


def _run_generation_branches(runtime, config, branches, by_id, subsets, full_threshold, initial_score):
    """Execute one DGM generation's branches concurrently across stages up to selfimprove_workers."""
    workers = min(config["selfimprove_workers"], max(1, len(branches)))
    small, medium_extra, full_extra = subsets
    outcomes = {}
    active = []

    for branch in branches:
        attempt = branch["attempt"]
        saved = runtime.load_record(f"dgm:{attempt}:result")
        if saved is not None:
            outcomes[attempt] = saved
            continue
        if runtime.stop_reason() and not runtime.started(attempt):
            continue
        parent_node = by_id[branch["parent_id"]]
        parent_id = parent_node["snapshot_id"]
        runtime.start(attempt, parent=parent_id)
        parent_report = runtime.evaluation_report(parent_node["primary_eval_id"])
        patches = _ancestor_patches(runtime, by_id, parent_id)
        dgm_ctx = dict(
            mode="self_improve",
            entry=branch["entry"],
            parent_score=parent_node["score"],
            ancestor_patches=patches,
            diagnose_max_attempts=config["diagnose_max_attempts"],
            max_evidence_chars=config["max_evidence_chars"],
        )
        active.append(
            dict(
                attempt=attempt,
                parent_id=parent_id,
                parent_report=parent_report,
                entry=branch["entry"],
                dgm_ctx=dgm_ctx,
            )
        )

    if not active:
        return [outcomes.get(b["attempt"]) for b in branches if b["attempt"] in outcomes]

    # Stage 1: Diagnose (parallel)
    diagnoses, diag_errors = _run_parallel_jobs_settled(
        runtime,
        [(item["attempt"], item) for item in active],
        workers,
        lambda attempt, item: runtime.submit_compute(
            f"{attempt}:diagnose",
            runtime.operator_spec("diagnose"),
            request=DiagnoseInput(
                parent=runtime.view(item["parent_id"]),
                rollout=item["parent_report"],
                stage_notes=dict(
                    mode=item["dgm_ctx"]["mode"],
                    entry=item["dgm_ctx"]["entry"],
                    parent_score=item["dgm_ctx"]["parent_score"],
                ),
            ),
            target_snapshot_id=item["parent_id"],
            slot="diagnose",
            role="diagnose",
            config_override=dict(
                mode=item["dgm_ctx"]["mode"],
                entry=item["dgm_ctx"]["entry"],
                diagnose_max_attempts=int(item["dgm_ctx"]["diagnose_max_attempts"]),
                max_evidence_chars=int(item["dgm_ctx"]["max_evidence_chars"]),
            ),
        ),
        settle_failures=True,
    )
    active_after_diag = []
    for item in active:
        attempt = item["attempt"]
        if attempt in diag_errors:
            parent_id = item["parent_id"]
            runtime.finish_attempt(
                attempt,
                "failed",
                f"DGM branch diagnose failed: {diag_errors[attempt]}",
                parent=parent_id,
            )
            # Diagnosis operator/infra failures do not invalidate the parent's own code.
            outcome = dict(admitted=False, candidate_id=None, parent_id=parent_id, parent_agent_success=True)
            runtime.record(f"dgm:{attempt}:result", outcome)
            outcomes[attempt] = outcome
        else:
            active_after_diag.append(item)

    # Stage 2: Optimize (parallel)
    edit_results, opt_errors = _run_parallel_jobs_settled(
        runtime,
        [(item["attempt"], item) for item in active_after_diag],
        workers,
        lambda attempt, item: runtime.submit_edit(
            f"{attempt}:optimize",
            item["parent_id"],
            runtime.operator_spec("optimize"),
            request=diagnoses[attempt],
            origin_parent_id=item["parent_id"],
            slot="optimize",
        ),
        settle_failures=True,
    )

    # Stage 3: Record candidates & Filter (parallel)
    filter_items = []
    for item in active_after_diag:
        attempt = item["attempt"]
        parent_id = item["parent_id"]
        if attempt in opt_errors:
            err = opt_errors[attempt]
            candidate_failed = _is_candidate_worker_error(err)
            runtime.finish_attempt(
                attempt,
                "failed",
                f"DGM {'self-referential worker' if candidate_failed else 'optimize'} failed: {err}",
                parent=parent_id,
            )
            outcome = dict(
                admitted=False,
                candidate_id=None,
                parent_id=parent_id,
                parent_agent_success=not candidate_failed,
            )
            runtime.record(f"dgm:{attempt}:result", outcome)
            outcomes[attempt] = outcome
            continue
        cand_snap, _receipt = edit_results[attempt]
        candidate = cand_snap.snapshot_id if cand_snap.snapshot_id != parent_id else None
        if candidate is None:
            runtime.finish_attempt(attempt, "no_change", "Empty or unchanged DGM proposal", parent=parent_id)
            outcome = dict(admitted=False, candidate_id=None, parent_id=parent_id)
            runtime.record(f"dgm:{attempt}:result", outcome)
            outcomes[attempt] = outcome
            continue
        diff_obj = runtime.state.diff(candidate, against=parent_id)
        mutation = {"snapshot_id": candidate, "diff": encode(diff_obj.files)}
        runtime.record_candidate(attempt, parent_id, mutation, item["parent_report"])
        item["mutation"] = mutation
        item["diff_files"] = diff_obj.files
        item["candidate_id"] = candidate
        filter_items.append(item)

    checks = _run_parallel_jobs(
        runtime,
        [(item["attempt"], item) for item in filter_items],
        workers,
        lambda attempt, item: runtime.submit_compute(
            f"{attempt}:filter",
            runtime.operator_spec("filter"),
            request=FilterInput(
                parent=runtime.view(item["parent_id"]),
                candidate=runtime.view(item["candidate_id"]),
                diff=item["diff_files"],
                rollout=item["parent_report"],
            ),
            target_snapshot_id=item["candidate_id"],
            slot="filter",
            role="filter",
        ),
    )

    eval_items = []
    for item in filter_items:
        attempt = item["attempt"]
        check = checks[attempt]
        if not check.accepted:
            runtime.finish_attempt(
                attempt, "rejected_filter", check.reason, parent=item["parent_id"], candidate=item["candidate_id"]
            )
            outcome = dict(admitted=False, candidate_id=item["candidate_id"], parent_id=item["parent_id"])
            runtime.record(f"dgm:{attempt}:result", outcome)
            outcomes[attempt] = outcome
        else:
            eval_items.append(item)

    # Stage 4: Staged Train Evaluation (small -> medium -> full, parallel per tier)
    small_reports = _run_eval_jobs(runtime, eval_items, workers, stage_suffix="small", task_ids=small)

    compiled_items = []
    medium_candidates = []
    for item in eval_items:
        attempt = item["attempt"]
        reports = [small_reports[attempt]]
        stats = _extract_outcome_stats(runtime, reports)
        item["reports"] = reports
        item["stats"] = stats
        if not _is_compiled(stats, len(small)):
            runtime.finish_attempt(
                attempt,
                "rejected_gate",
                "DGM candidate failed compilation/non-empty output check",
                parent=item["parent_id"],
                candidate=item["candidate_id"],
                evaluation_refs=runtime.evaluation_refs(reports),
            )
            outcome = dict(admitted=False, candidate_id=item["candidate_id"], parent_id=item["parent_id"])
            runtime.record(f"dgm:{attempt}:result", outcome)
            outcomes[attempt] = outcome
            continue
        compiled_items.append(item)
        if medium_extra and stats["score"] >= config["test_more_threshold"]:
            medium_candidates.append(item)

    if medium_candidates:
        med_reports = _run_eval_jobs(runtime, medium_candidates, workers, stage_suffix="medium", task_ids=medium_extra)
        for item in medium_candidates:
            item["reports"].append(med_reports[item["attempt"]])
            item["stats"] = _extract_outcome_stats(runtime, item["reports"])

    full_candidates = [
        item for item in compiled_items if full_extra and item["stats"]["score"] >= full_threshold
    ]
    if full_candidates:
        full_reports = _run_eval_jobs(runtime, full_candidates, workers, stage_suffix="full", task_ids=full_extra)
        for item in full_candidates:
            item["reports"].append(full_reports[item["attempt"]])
            item["stats"] = _extract_outcome_stats(runtime, item["reports"])

    # Stage 5: Optional post_improve_diagnose (parallel)
    post_diagnoses = {}
    if config["post_improve_diagnose"] and compiled_items:
        post_jobs = []
        for item in compiled_items:
            attempt = item["attempt"]
            candidate_patch = _snapshot_diff(runtime, item["parent_id"], item["candidate_id"])
            post_dgm = dict(
                mode="post_improve",
                entry=item["entry"],
                candidate_patch=candidate_patch,
                before_rollout=operator_feedback(item["parent_report"]),
                diagnose_max_attempts=config["diagnose_max_attempts"],
                max_evidence_chars=config["max_evidence_chars"],
            )
            post_jobs.append((attempt, (item, post_dgm)))
        raw_post = _run_parallel_jobs(
            runtime,
            post_jobs,
            workers,
            lambda attempt, pair: runtime.submit_compute(
                f"{attempt}:post-diagnose",
                runtime.operator_spec("diagnose"),
                request=DiagnoseInput(
                    parent=runtime.view(pair[0]["candidate_id"]),
                    rollout=pair[0]["reports"][0],
                    stage_notes=dict(
                        mode=pair[1]["mode"],
                        entry=pair[1]["entry"],
                        parent_id=pair[0]["parent_id"],
                        before_eval_id=pair[0]["parent_report"].get("evaluation_id"),
                    ),
                ),
                target_snapshot_id=pair[0]["candidate_id"],
                slot="diagnose",
                role="diagnose",
                config_override=dict(
                    mode=pair[1]["mode"],
                    entry=pair[1]["entry"],
                    diagnose_max_attempts=int(pair[1]["diagnose_max_attempts"]),
                    max_evidence_chars=int(pair[1]["max_evidence_chars"]),
                ),
            ),
        )
        for attempt, diag in raw_post.items():
            try:
                parsed = json.loads(diag.summary)
            except (TypeError, ValueError):
                parsed = diag.summary
            runtime.record(f"dgm:{attempt}:post-diagnose", parsed)
            post_diagnoses[attempt] = parsed

    # Stage 6: Archive admission in deterministic branch order
    for item in compiled_items:
        attempt = item["attempt"]
        parent_id = item["parent_id"]
        candidate = item["candidate_id"]
        reports = item["reports"]
        stats = item["stats"]
        admitted = _should_admit(stats, initial_score, config["update_archive"], config["eval_noise"])
        if admitted:
            runtime.retain_update(
                attempt,
                parent_id,
                candidate,
                f"DGM archive admission ({config['update_archive']}; train={stats['score']:.4f})",
            )
            node = dict(
                snapshot_id=candidate,
                parent_id=parent_id,
                children_count=0,
                score=stats["score"],
                submitted=stats["submitted"],
                resolved_ids=stats["resolved_ids"],
                unresolved_ids=stats["unresolved_ids"],
                empty_ids=stats["empty_ids"],
                has_context_length_error=stats["has_context_length_error"],
                primary_eval_id=reports[0]["evaluation_id"],
                eval_ids=[report["evaluation_id"] for report in reports],
            )
            if attempt in post_diagnoses:
                node["improvement_diagnosis"] = post_diagnoses[attempt]
            outcome = dict(admitted=True, candidate_id=candidate, parent_id=parent_id, node=node)
        else:
            runtime.finish_attempt(
                attempt,
                "rejected_gate",
                f"DGM keep_better rejected candidate (train={stats['score']:.4f})",
                parent=parent_id,
                candidate=candidate,
                evaluation_refs=runtime.evaluation_refs(reports),
            )
            outcome = dict(admitted=False, candidate_id=candidate, parent_id=parent_id)
        runtime.record(f"dgm:{attempt}:result", outcome)
        outcomes[attempt] = outcome

    return [outcomes.get(b["attempt"]) for b in branches if b["attempt"] in outcomes]


def _select_best_on_val(runtime, root, archive, max_val_candidates):
    """Evaluate top archived candidates on full Validation and select the best retained snapshot."""
    baseline = runtime.evaluation_report("baseline")
    metric = runtime.config["primary_metric"]
    direction = baseline["conditions"]["metrics"][metric]["direction"]
    best_snapshot = root
    best_eval_id = "baseline"
    best_score = _primary_score(runtime, baseline)

    non_root = [node for node in archive if node["snapshot_id"] != root]
    ranked = sorted(non_root, key=lambda item: item["score"], reverse=(direction == "maximize"))
    seen = {root}
    shortlist = []
    for node in ranked:
        snap = node["snapshot_id"]
        if snap not in seen:
            seen.add(snap)
            shortlist.append(snap)
        if len(shortlist) >= max_val_candidates:
            break

    for index, snapshot_id in enumerate(shortlist):
        if runtime.stop_reason() and runtime.evaluation_report(f"dgm:val:{index}:{snapshot_id}") is None:
            break
        report = runtime.evaluate(f"dgm:val:{index}:{snapshot_id}", snapshot_id, "val")
        if not report["complete"]:
            continue
        score = _primary_score(runtime, report)
        if _is_better(score, best_score, direction):
            best_score = score
            best_snapshot = snapshot_id
            best_eval_id = report["evaluation_id"]
    return best_snapshot, best_eval_id


class Orchestrator:
    @staticmethod
    def run(ctx):
        runtime, config, root = ctx.runtime, dict(ctx.config), ctx.root
        baseline = runtime.evaluate("baseline", root, "val")
        if not baseline["complete"]:
            return runtime.finish_selected(runtime.stop_reason() or "baseline_failed", [], None)

        train_tasks = [task.task_id for task in runtime.tasks if task.split == "train"]
        if not train_tasks:
            raise ValueError("DGM requires nonempty Train tasks")
        subsets = staged_task_subsets(train_tasks, config)
        small = subsets[0]

        init_train = runtime.evaluate("dgm:init:train:small", root, "train", task_ids=small)
        if not init_train["complete"]:
            return runtime.finish_selected(runtime.stop_reason() or "baseline_failed", [root], root)
        init_stats = _extract_outcome_stats(runtime, [init_train])
        initial_node = dict(
            snapshot_id=root,
            parent_id=None,
            children_count=0,
            score=init_stats["score"],
            submitted=init_stats["submitted"],
            resolved_ids=init_stats["resolved_ids"],
            unresolved_ids=init_stats["unresolved_ids"],
            empty_ids=init_stats["empty_ids"],
            has_context_length_error=init_stats["has_context_length_error"],
            primary_eval_id=init_train["evaluation_id"],
            eval_ids=[init_train["evaluation_id"]],
        )

        start, imported = runtime.import_round("dgm")
        state = imported or dict(archive=[initial_node], initial_score=init_stats["score"])
        reason = "max_generation"

        for gen in runtime.rounds("dgm", start):
            plan_key = f"dgm:gen:{gen}:plan"
            if runtime.stop_reason() and runtime.load_record(plan_key) is None:
                reason = runtime.stop_reason()
                break
            saved_state = runtime.load_record(f"dgm:gen:{gen}:state")
            if saved_state is not None:
                state = saved_state
                runtime.commit_round("dgm", gen, state, [node["snapshot_id"] for node in state["archive"]])
                continue

            archive = [dict(node) for node in state["archive"]]
            by_id = {node["snapshot_id"]: node for node in archive}
            plan = runtime.load_record(plan_key)
            if plan is None:
                rng = random.Random(runtime_seed(runtime, config) + gen * 997)
                selected_ids = choose_parents(
                    archive,
                    config["selfimprove_size"],
                    method=config["choose_method"],
                    rng=rng,
                )
                branches = [
                    dict(
                        attempt=f"attempt-{gen}-{slot}",
                        parent_id=parent_id,
                        entry=choose_entry(
                            by_id.get(parent_id),
                            enable_meta_entries=config["enable_meta_entries"],
                            meta_entry_prob=config["meta_entry_prob"],
                            rng=rng,
                        ),
                    )
                    for slot, parent_id in enumerate(selected_ids)
                ]
                full_threshold = _full_eval_threshold(
                    archive,
                    state["initial_score"],
                    len(train_tasks),
                    config["full_eval_min_threshold"],
                )
                plan = runtime.record(plan_key, dict(branches=branches, full_threshold=full_threshold))

            try:
                outcomes = _run_generation_branches(
                    runtime,
                    config,
                    plan["branches"],
                    by_id,
                    subsets,
                    plan["full_threshold"],
                    state["initial_score"],
                )
            except BudgetExhausted as exc:
                reason = str(exc)
                break
            except FAILURES:
                reason = "round_failed"
                break

            for outcome in outcomes:
                if not outcome.get("parent_agent_success", True):
                    parent_node = by_id.get(outcome["parent_id"])
                    if parent_node is not None:
                        parent_node["valid_parent"] = False
                if outcome.get("admitted"):
                    node = outcome["node"]
                    archive.append(node)
                    by_id[node["snapshot_id"]] = node
                    parent_node = by_id.get(outcome["parent_id"])
                    if parent_node is not None:
                        parent_node["children_count"] = parent_node.get("children_count", 0) + 1

            state = dict(archive=archive, initial_score=state["initial_score"])
            runtime.record(f"dgm:gen:{gen}:state", state)
            runtime.commit_round("dgm", gen, state, [node["snapshot_id"] for node in archive])
            runtime.checkpoint("dgm:generation-committed")
            if runtime.stop_reason():
                reason = runtime.stop_reason()
                break

        retained = list(dict.fromkeys(node["snapshot_id"] for node in state["archive"]))
        best_snapshot, best_val_id = _select_best_on_val(runtime, root, state["archive"], config["max_val_candidates"])
        return runtime.finish_selected(reason, retained, best_snapshot, selected_evaluation=best_val_id)
