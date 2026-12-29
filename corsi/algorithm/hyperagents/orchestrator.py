# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""HyperAgents (DGM-H) open-ended metacognitive self-modification orchestrator for CO-RSI."""

import difflib
import random

from corsi.adapters.worker.agent import CandidateWorkerError
from corsi.algorithm.hyperagents.config import normalize_config, prepare, staged_task_subsets
from corsi.algorithm.hyperagents.operators import adjusted_score, choose_parent
from corsi.contracts.models import DiagnoseInput, FilterInput
from corsi.kernel.batching import FAILURES
from corsi.kernel.dispatch.worker import encode
from corsi.kernel.evaluation.evaluator import operator_feedback
from corsi.orchestration.context import runtime_max_attempts, runtime_seed
from corsi.substrate.metering.llm_meter import BudgetExhausted
from corsi.substrate.sandbox.sandbox_hook import SandboxHookError

_AGENT_FAILURES = FAILURES + (CandidateWorkerError,)

__all__ = ["Orchestrator", "normalize_config", "prepare"]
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
        patch = "".join(
            difflib.unified_diff(old_lines, new_lines, fromfile=f"a/{path}", tofile=f"b/{path}")
        )
        if patch:
            diffs.append(patch)
    return "\n".join(diffs)


def _ancestor_patches(runtime, by_id, snapshot_id):
    """Collect ordered unified diffs from root to snapshot_id."""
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


def _extract_train_stats(runtime, reports):
    """Aggregate Train primary metric and completion stats across staged/full reports."""
    metric = runtime.config["primary_metric"]
    weighted_sum = 0.0
    total_items = 0
    direction = "maximize"
    resolved, unresolved = [], []
    for report in reports:
        direction = report["conditions"]["metrics"][metric]["direction"]
        feedback = operator_feedback(report)
        for item in feedback.get("items", ()):
            task_id = item["task_id"]
            total_items += 1
            score = float(item.get("scores", {}).get(metric, 0.0))
            weighted_sum += score
            is_ok = score > 0.0 if direction == "maximize" else score <= 0.0
            (resolved if is_ok else unresolved).append(task_id)
    if total_items > 0:
        avg_score = weighted_sum / total_items
    elif reports:
        avg_score = _primary_score(runtime, reports[-1])
    else:
        avg_score = 0.0
    return dict(
        score=avg_score,
        direction=direction,
        submitted=total_items,
        resolved_ids=resolved,
        unresolved_ids=unresolved,
    )


def _should_run_full_eval(score, threshold, strict_gt):
    if strict_gt:
        return score > threshold
    return score >= threshold


def _build_archive_summary(archive, parent_id, *, run_baseline, max_entries):
    """Build Train-only archive summary (mirrors copy_prev_eval_to_container pruning Val/Test)."""
    if run_baseline == "no_archive":
        entries = [node for node in archive if node["snapshot_id"] == parent_id]
    else:
        entries = list(archive)
        if len(entries) > max_entries:
            entries = entries[-max_entries:]
    return [
        dict(
            gen_id=node["gen_id"],
            snapshot_id=node["snapshot_id"],
            parent_id=node["parent_id"],
            train_score=node["score"],
            adjusted_train_score=adjusted_score(node, score_split="train"),
            run_full_eval=node.get("run_full_eval", True),
            valid_parent=node.get("valid_parent", True),
            children_count=node.get("children_count", 0),
            submitted=node.get("submitted", 0),
        )
        for node in entries
    ]


def _fixed_meta_files_from_root(runtime, root, meta_paths):
    root_files = runtime.view(root).files
    fixed = {}
    for path in meta_paths:
        if path in root_files:
            try:
                fixed[path] = root_files[path].decode("utf-8")
            except UnicodeDecodeError:
                continue
    return fixed


def _select_parent_with_hook(runtime, archive, config, *, gen, selection_method, rng):
    """Select parent using evolved select_next_parent.py when enabled, falling back safely on errors."""
    if not config["edit_select_parent"] or config["run_baseline"] == "no_archive":
        return (
            choose_parent(
                archive,
                method=selection_method,
                rng=rng,
                top_k_midpoint=config["top_k_midpoint"],
                sigmoid_scale=config["sigmoid_scale"],
                child_penalty_mode=config["child_penalty_mode"],
                score_split=config["parent_score_split"],
            ),
            False,
            None,
        )
    entrypoint = config["select_parent_entrypoint"]
    eligible = [node for node in archive if node.get("valid_parent", True)]
    if not eligible:
        eligible = [archive[0]]
    eligible_ids = {node["snapshot_id"] for node in eligible}
    hook_snap = None
    for node in reversed(eligible):
        snap_id = node["snapshot_id"]
        if entrypoint in runtime.view(snap_id).files:
            hook_snap = snap_id
            break
    fallback_reason = "missing_entrypoint"
    if hook_snap is not None:
        payload = dict(
            gen_id=gen + 1,
            seed=runtime_seed(runtime, config) + gen * 997,
            score_split=config["parent_score_split"],
            archive=[
                dict(
                    snapshot_id=node["snapshot_id"],
                    parent_id=node["parent_id"],
                    gen_id=node["gen_id"],
                    score=adjusted_score(node, score_split=config["parent_score_split"]),
                    train_score=adjusted_score(node, score_split="train"),
                    val_score=node.get("val_score"),
                    children_count=node.get("children_count", 0),
                    run_full_eval=node.get("run_full_eval", True),
                )
                for node in eligible
            ],
        )
        try:
            picked = runtime.run_sandbox_hook(
                f"hyperagents:gen:{gen}:select_parent",
                hook_snap,
                entrypoint,
                payload,
                function_name="select_next_parent",
                timeout=config["sandbox_hook_timeout"],
            )
            parent_id = picked.get("parent_id") if isinstance(picked, dict) else picked
            if isinstance(parent_id, str) and parent_id in eligible_ids:
                return parent_id, False, None
            fallback_reason = "invalid_return"
        except (SandboxHookError, ValueError, *FAILURES) as exc:
            fallback_reason = f"{type(exc).__name__}: {exc}"
    return (
        choose_parent(
            archive,
            method=selection_method,
            rng=rng,
            top_k_midpoint=config["top_k_midpoint"],
            sigmoid_scale=config["sigmoid_scale"],
            child_penalty_mode=config["child_penalty_mode"],
            score_split=config["parent_score_split"],
        ),
        True,
        fallback_reason,
    )


def _ensemble_member_eval_ids(archive, *, split, max_members, score_split):
    """Collect archived evaluation IDs of top eligible first-order members for ensemble aggregation."""
    candidates = [
        node
        for node in archive
        if node.get("valid_parent", True) and not node.get("is_ensemble", False)
    ]
    ranked = sorted(
        candidates,
        key=lambda item: float(adjusted_score(item, score_split=score_split) or 0.0),
        reverse=True,
    )[:max_members]
    if split == "val":
        return [node["val_eval_id"] for node in ranked if node.get("val_eval_id")]
    return [node["primary_eval_id"] for node in ranked if node.get("primary_eval_id")]


def _select_best_on_val(runtime, root, archive, max_val_candidates):
    """Select the best retained snapshot on full Validation, reusing existing per-generation Val reports."""
    baseline = runtime.evaluation_report("baseline")
    metric = runtime.config["primary_metric"]
    direction = baseline["conditions"]["metrics"][metric]["direction"]
    best_snapshot = root
    best_eval_id = "baseline"
    best_score = _primary_score(runtime, baseline)

    non_root = [
        node
        for node in archive
        if node["snapshot_id"] != root and node.get("valid_parent", True)
    ]

    # First consider all candidates that already have a complete full Validation report (no extra cost).
    seen = {root}
    pending = []
    for node in non_root:
        snap = node["snapshot_id"]
        if snap in seen:
            continue
        val_eval_id = node.get("val_eval_id")
        if val_eval_id:
            report = runtime.evaluation_report(val_eval_id)
            if report and report.get("complete"):
                seen.add(snap)
                score = _primary_score(runtime, report)
                if _is_better(score, best_score, direction):
                    best_score = score
                    best_snapshot = snap
                    best_eval_id = report["evaluation_id"]
                continue
        if adjusted_score(node, score_split="train") is not None:
            pending.append(node)

    ranked = sorted(
        pending,
        key=lambda item: float(adjusted_score(item, score_split="train") or 0.0),
        reverse=(direction == "maximize"),
    )
    shortlist = []
    for node in ranked:
        snap = node["snapshot_id"]
        if snap not in seen:
            seen.add(snap)
            shortlist.append(snap)
        if len(shortlist) >= max_val_candidates:
            break

    for index, snapshot_id in enumerate(shortlist):
        eval_key = f"hyperagents:val:{index}:{snapshot_id}"
        if runtime.stop_reason() and runtime.evaluation_report(eval_key) is None:
            break
        report = runtime.evaluate(eval_key, snapshot_id, "val")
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
            raise ValueError("HyperAgents requires nonempty Train tasks")
        staged_tasks, full_extra, staged_frac = staged_task_subsets(train_tasks, config)

        # Evaluate initial hyperagent on Train (staged -> full if applicable)
        init_staged = runtime.evaluate("hyperagents:init:train:staged", root, "train", task_ids=staged_tasks)
        if not init_staged["complete"]:
            return runtime.finish_selected(runtime.stop_reason() or "baseline_failed", [root], root)
        init_reports = [init_staged]
        init_stats = _extract_train_stats(runtime, init_reports)
        init_full = not full_extra
        if full_extra and _should_run_full_eval(
            init_stats["score"], config["staged_eval_threshold"], config["staged_eval_strict_gt"]
        ):
            init_extra = runtime.evaluate("hyperagents:init:train:full", root, "train", task_ids=full_extra)
            if init_extra["complete"]:
                init_reports.append(init_extra)
                init_stats = _extract_train_stats(runtime, init_reports)
                init_full = True

        initial_node = dict(
            gen_id="initial",
            snapshot_id=root,
            parent_id=None,
            children_count=0,
            score=init_stats["score"],
            val_score=_primary_score(runtime, baseline),
            val_eval_id=baseline["evaluation_id"],
            val_full_eval=True,
            submitted=init_stats["submitted"],
            run_full_eval=init_full,
            staged_eval_frac=1.0 if init_full else staged_frac,
            valid_parent=True,
            primary_eval_id=init_reports[0]["evaluation_id"],
            eval_ids=[report["evaluation_id"] for report in init_reports] + [baseline["evaluation_id"]],
        )

        # Effective parent selection mode (official: no_archive forces latest)
        selection_method = "latest" if config["run_baseline"] == "no_archive" else config["parent_selection"]
        fixed_meta_files = (
            _fixed_meta_files_from_root(runtime, root, config["meta_agent_paths"])
            if config["run_baseline"] == "no_selfimprove"
            else None
        )

        start, imported = runtime.import_round("hyperagents")
        state = imported or dict(archive=[initial_node])
        reason = "max_generation"

        for gen in runtime.rounds("hyperagents", start):
            plan_key = f"hyperagents:gen:{gen}:plan"
            if runtime.stop_reason() and runtime.load_record(plan_key) is None:
                reason = runtime.stop_reason()
                break
            saved_state = runtime.load_record(f"hyperagents:gen:{gen}:state")
            if saved_state is not None:
                state = saved_state
                runtime.commit_round(
                    "hyperagents", gen, state, [node["snapshot_id"] for node in state["archive"]]
                )
                continue

            archive = [dict(node) for node in state["archive"]]
            by_id = {node["snapshot_id"]: node for node in archive}
            plan = runtime.load_record(plan_key)
            if plan is None:
                rng = random.Random(runtime_seed(runtime, config) + gen * 997)
                parent_id, selection_fallback, selection_fallback_reason = _select_parent_with_hook(
                    runtime,
                    archive,
                    config,
                    gen=gen,
                    selection_method=selection_method,
                    rng=rng,
                )
                total_gens = runtime_max_attempts(runtime) or 0
                plan_data = dict(
                    attempt=f"attempt-{gen}",
                    parent_id=parent_id,
                    iterations_left=max(0, total_gens - (gen + 1)),
                    selection_fallback=selection_fallback,
                )
                if selection_fallback_reason is not None:
                    plan_data["selection_fallback_reason"] = selection_fallback_reason
                plan = runtime.record(plan_key, plan_data)

            attempt = plan["attempt"]
            parent_id = plan["parent_id"]
            parent_node = by_id.get(parent_id)
            if parent_node is None:
                raise KeyError(parent_id)
            outcome = runtime.load_record(f"hyperagents:{attempt}:result")

            if outcome is None:
                runtime.start(attempt, parent=parent_id)
                parent_report = runtime.evaluation_report(parent_node["primary_eval_id"])
                patches = _ancestor_patches(runtime, by_id, parent_id)
                archive_summary = _build_archive_summary(
                    archive,
                    parent_id,
                    run_baseline=config["run_baseline"],
                    max_entries=config["max_archive_entries_in_context"],
                )
                ha_ctx = dict(
                    gen_id=gen + 1,
                    iterations_left=plan["iterations_left"],
                    run_baseline=config["run_baseline"],
                    meta_agent_paths=list(config["meta_agent_paths"]),
                    fixed_meta_files=fixed_meta_files,
                    ancestor_patches=patches,
                    archive_summary=archive_summary,
                    diagnose_max_attempts=config["diagnose_max_attempts"],
                    max_evidence_chars=config["max_evidence_chars"],
                    reset_task_agent=config["reset_task_agent"],
                    reset_meta_agent=config["reset_meta_agent"],
                    repo_path="./",
                )

                try:
                    ha_stage_notes = dict(
                        gen_id=ha_ctx["gen_id"],
                        iterations_left=ha_ctx["iterations_left"],
                        run_baseline=ha_ctx["run_baseline"],
                        meta_agent_paths=list(ha_ctx["meta_agent_paths"]),
                        archive_summary=list(ha_ctx["archive_summary"]),
                        reset_task_agent=ha_ctx["reset_task_agent"],
                        reset_meta_agent=ha_ctx["reset_meta_agent"],
                        repo_path=ha_ctx["repo_path"],
                    )
                    if config["run_baseline"] == "no_selfimprove":
                        ha_stage_notes["fixed_meta_snapshot_id"] = root
                    diagnosis = runtime.compute(
                        f"{attempt}:diagnose",
                        runtime.operator_spec("diagnose"),
                        request=DiagnoseInput(
                            parent=runtime.view(parent_id),
                            rollout=parent_report,
                            stage_notes=ha_stage_notes,
                        ),
                        target_snapshot_id=parent_id,
                        slot="diagnose",
                        role="diagnose",
                        config_override=dict(
                            gen_id=int(ha_ctx["gen_id"]),
                            iterations_left=int(ha_ctx["iterations_left"]),
                            run_baseline=ha_ctx["run_baseline"],
                            diagnose_max_attempts=int(ha_ctx["diagnose_max_attempts"]),
                            max_evidence_chars=int(ha_ctx["max_evidence_chars"]),
                            reset_task_agent=bool(ha_ctx["reset_task_agent"]),
                            reset_meta_agent=bool(ha_ctx["reset_meta_agent"]),
                            repo_path=str(ha_ctx["repo_path"]),
                        ),
                    )
                    cand_snap, _receipt = runtime.edit(
                        f"{attempt}:optimize",
                        parent_id,
                        runtime.operator_spec("optimize"),
                        request=diagnosis,
                        origin_parent_id=parent_id,
                        slot="optimize",
                    )
                except BudgetExhausted as exc:
                    reason = str(exc)
                    break
                except _AGENT_FAILURES:
                    # Mirror generate_loop.py: mark parent invalid when meta agent fails
                    runtime.finish_attempt(
                        attempt,
                        "failed",
                        "HyperAgents meta agent failed during self-modification",
                        parent=parent_id,
                    )
                    outcome = dict(admitted=False, parent_id=parent_id, parent_agent_success=False)
                    runtime.record(f"hyperagents:{attempt}:result", outcome)
                else:
                    candidate = cand_snap.snapshot_id if cand_snap.snapshot_id != parent_id else None
                    if candidate is None:
                        runtime.finish_attempt(
                            attempt,
                            "no_change",
                            "HyperAgents meta agent produced no workspace diff",
                            parent=parent_id,
                        )
                        outcome = dict(
                            admitted=False,
                            candidate_id=None,
                            parent_id=parent_id,
                            parent_agent_success=True,
                        )
                        runtime.record(f"hyperagents:{attempt}:result", outcome)
                    else:
                        diff_obj = runtime.state.diff(candidate, against=parent_id)
                        mutation = {"snapshot_id": candidate, "diff": encode(diff_obj.files)}
                        runtime.record_candidate(attempt, parent_id, mutation, parent_report)
                        check = runtime.compute(
                            f"{attempt}:filter",
                            runtime.operator_spec("filter"),
                            request=FilterInput(
                                parent=runtime.view(parent_id),
                                candidate=runtime.view(candidate),
                                diff=diff_obj.files,
                                rollout=parent_report,
                            ),
                            target_snapshot_id=candidate,
                            slot="filter",
                            role="filter",
                        )
                        if not check.accepted:
                            runtime.finish_attempt(
                                attempt,
                                "rejected_filter",
                                check.reason,
                                parent=parent_id,
                                candidate=candidate,
                            )
                            outcome = dict(
                                admitted=False,
                                candidate_id=candidate,
                                parent_id=parent_id,
                                parent_agent_success=True,
                            )
                            runtime.record(f"hyperagents:{attempt}:result", outcome)
                        elif config["run_baseline"] == "no_selfimprove" and any(
                            runtime.view(candidate).files.get(p) != runtime.view(parent_id).files.get(p)
                            for p in config["meta_agent_paths"]
                        ):
                            runtime.finish_attempt(
                                attempt,
                                "rejected_filter",
                                "HyperAgents no_selfimprove disallows modifying meta_agent_paths",
                                parent=parent_id,
                                candidate=candidate,
                            )
                            outcome = dict(
                                admitted=False,
                                candidate_id=candidate,
                                parent_id=parent_id,
                                parent_agent_success=True,
                            )
                            runtime.record(f"hyperagents:{attempt}:result", outcome)
                        else:
                            opt_mode = config["optimize_option"]
                            has_ensemble = config["ensemble_entrypoint"] in runtime.view(candidate).files
                            train_members = (
                                _ensemble_member_eval_ids(
                                    archive,
                                    split="train",
                                    max_members=config["ensemble_max_members"],
                                    score_split="train",
                                )
                                if opt_mode in ("ensemble", "both") and has_ensemble
                                else []
                            )
                            use_pure_ensemble = opt_mode == "ensemble" and len(train_members) >= 2

                            reports = []
                            stats = None
                            run_full = False
                            val_score = None
                            val_eval_id = None
                            is_ensemble = False

                            if use_pure_ensemble:
                                ens_train = runtime.evaluate_ensemble(
                                    f"{attempt}:train:ensemble",
                                    candidate,
                                    train_members,
                                    "train",
                                    attempt=attempt,
                                    task_ids=staged_tasks,
                                    entrypoint=config["ensemble_entrypoint"],
                                    timeout=config["sandbox_hook_timeout"],
                                )
                                if not ens_train["complete"]:
                                    runtime.finish_attempt(
                                        attempt,
                                        "rejected_gate",
                                        "HyperAgents candidate failed ensemble Train evaluation",
                                        parent=parent_id,
                                        candidate=candidate,
                                        evaluation_refs=runtime.evaluation_refs([ens_train]),
                                    )
                                    outcome = dict(
                                        admitted=False,
                                        candidate_id=candidate,
                                        parent_id=parent_id,
                                        parent_agent_success=True,
                                    )
                                    runtime.record(f"hyperagents:{attempt}:result", outcome)
                                else:
                                    reports = [ens_train]
                                    stats = _extract_train_stats(runtime, reports)
                                    run_full = not full_extra
                                    is_ensemble = True
                                    if config["parent_score_split"] == "val":
                                        val_members = _ensemble_member_eval_ids(
                                            archive,
                                            split="val",
                                            max_members=config["ensemble_max_members"],
                                            score_split="val",
                                        )
                                        if len(val_members) >= 2:
                                            ens_val = runtime.evaluate_ensemble(
                                                f"{attempt}:val:ensemble",
                                                candidate,
                                                val_members,
                                                "val",
                                                attempt=attempt,
                                                entrypoint=config["ensemble_entrypoint"],
                                                timeout=config["sandbox_hook_timeout"],
                                            )
                                            if ens_val["complete"]:
                                                val_score = _primary_score(runtime, ens_val)
                                                val_eval_id = ens_val["evaluation_id"]
                            else:
                                # Two-stage Train evaluation: staged -> full (mirrors generate_loop.py)
                                try:
                                    staged_report = runtime.evaluate(
                                        f"{attempt}:train:staged",
                                        candidate,
                                        "train",
                                        attempt=attempt,
                                        task_ids=staged_tasks,
                                    )
                                except BudgetExhausted as exc:
                                    reason = str(exc)
                                    break
                                if not staged_report["complete"]:
                                    runtime.finish_attempt(
                                        attempt,
                                        "rejected_gate",
                                        "HyperAgents candidate failed staged Train evaluation",
                                        parent=parent_id,
                                        candidate=candidate,
                                        evaluation_refs=runtime.evaluation_refs([staged_report]),
                                    )
                                    outcome = dict(
                                        admitted=False,
                                        candidate_id=candidate,
                                        parent_id=parent_id,
                                        parent_agent_success=True,
                                    )
                                    runtime.record(f"hyperagents:{attempt}:result", outcome)
                                else:
                                    reports = [staged_report]
                                    stats = _extract_train_stats(runtime, reports)
                                    run_full = not full_extra
                                    if full_extra and _should_run_full_eval(
                                        stats["score"],
                                        config["staged_eval_threshold"],
                                        config["staged_eval_strict_gt"],
                                    ):
                                        try:
                                            full_report = runtime.evaluate(
                                                f"{attempt}:train:full",
                                                candidate,
                                                "train",
                                                attempt=attempt,
                                                task_ids=full_extra,
                                            )
                                        except BudgetExhausted as exc:
                                            reason = str(exc)
                                            break
                                        if full_report["complete"]:
                                            reports.append(full_report)
                                            stats = _extract_train_stats(runtime, reports)
                                            run_full = True

                                    if config["parent_score_split"] == "val":
                                        try:
                                            val_report = runtime.evaluate(
                                                f"{attempt}:val",
                                                candidate,
                                                "val",
                                                attempt=attempt,
                                            )
                                        except BudgetExhausted as exc:
                                            reason = str(exc)
                                            break
                                        if val_report["complete"]:
                                            val_score = _primary_score(runtime, val_report)
                                            val_eval_id = val_report["evaluation_id"]

                                    if opt_mode == "both" and len(train_members) >= 2:
                                        ens_train = runtime.evaluate_ensemble(
                                            f"{attempt}:train:ensemble",
                                            candidate,
                                            train_members,
                                            "train",
                                            attempt=attempt,
                                            task_ids=staged_tasks,
                                            entrypoint=config["ensemble_entrypoint"],
                                            timeout=config["sandbox_hook_timeout"],
                                        )
                                        if ens_train["complete"]:
                                            ens_stats = _extract_train_stats(runtime, [ens_train])
                                            if _is_better(ens_stats["score"], stats["score"], stats["direction"]):
                                                reports = [ens_train]
                                                stats = ens_stats
                                                run_full = not full_extra
                                                is_ensemble = True
                                            if config["parent_score_split"] == "val":
                                                val_members = _ensemble_member_eval_ids(
                                                    archive,
                                                    split="val",
                                                    max_members=config["ensemble_max_members"],
                                                    score_split="val",
                                                )
                                                if len(val_members) >= 2:
                                                    ens_val = runtime.evaluate_ensemble(
                                                        f"{attempt}:val:ensemble",
                                                        candidate,
                                                        val_members,
                                                        "val",
                                                        attempt=attempt,
                                                        entrypoint=config["ensemble_entrypoint"],
                                                        timeout=config["sandbox_hook_timeout"],
                                                    )
                                                    if ens_val["complete"]:
                                                        ens_val_score = _primary_score(runtime, ens_val)
                                                        direction = ens_val["conditions"]["metrics"][
                                                            runtime.config["primary_metric"]
                                                        ]["direction"]
                                                        if val_score is None or _is_better(
                                                            ens_val_score, val_score, direction
                                                        ):
                                                            val_score = ens_val_score
                                                            val_eval_id = ens_val["evaluation_id"]
                                                            is_ensemble = True

                            if stats is not None:
                                runtime.retain_update(
                                    attempt,
                                    parent_id,
                                    candidate,
                                    (
                                        f"HyperAgents archive admission "
                                        f"(train={stats['score']:.4f}, full_eval={run_full}"
                                        + (f", val={val_score:.4f})" if val_score is not None else ")")
                                    ),
                                )
                                eval_ids = [report["evaluation_id"] for report in reports]
                                if val_eval_id is not None:
                                    eval_ids.append(val_eval_id)
                                node = dict(
                                    gen_id=gen + 1,
                                    snapshot_id=candidate,
                                    parent_id=parent_id,
                                    children_count=0,
                                    score=stats["score"],
                                    val_score=val_score,
                                    val_eval_id=val_eval_id,
                                    val_full_eval=val_eval_id is not None,
                                    submitted=stats["submitted"],
                                    run_full_eval=run_full,
                                    staged_eval_frac=1.0 if run_full else staged_frac,
                                    valid_parent=True,
                                    is_ensemble=is_ensemble,
                                    primary_eval_id=reports[0]["evaluation_id"],
                                    eval_ids=eval_ids,
                                )
                                outcome = dict(
                                    admitted=True,
                                    candidate_id=candidate,
                                    parent_id=parent_id,
                                    parent_agent_success=True,
                                    node=node,
                                )
                                runtime.record(f"hyperagents:{attempt}:result", outcome)

            if not outcome.get("parent_agent_success", True):
                parent_node["valid_parent"] = False
            if outcome.get("admitted"):
                node = outcome["node"]
                archive.append(node)
                by_id[node["snapshot_id"]] = node
                parent_node["children_count"] = parent_node.get("children_count", 0) + 1

            state = dict(archive=archive)
            runtime.record(f"hyperagents:gen:{gen}:state", state)
            runtime.commit_round(
                "hyperagents", gen, state, [node["snapshot_id"] for node in archive]
            )
            runtime.checkpoint("hyperagents:generation-committed")
            if runtime.stop_reason():
                reason = runtime.stop_reason()
                break

        retained = list(dict.fromkeys(node["snapshot_id"] for node in state["archive"]))
        best_snapshot, best_val_id = _select_best_on_val(
            runtime, root, state["archive"], config["max_val_candidates"]
        )
        return runtime.finish_selected(reason, retained, best_snapshot, selected_evaluation=best_val_id)
