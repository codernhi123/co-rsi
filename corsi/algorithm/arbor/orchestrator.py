# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Arbor Hypothesis-Tree Refinement (HTR) orchestrator for CO-RSI.

Paper:
    Toward Generalist Autonomous Research via Hypothesis-Tree Refinement
    (Jiajie Jin, Yuyang Hu, ..., Zhicheng Dou, 2026, arXiv:2606.11926v1)

Reference repository:
    URL: https://github.com/RUC-NLPIR/Arbor
    Version: v0.1.0 (local snapshot synced through 2026-06-30 release notes)
    Core reference files:
        - ``src/coordinator/orchestrator.py``
        - ``src/coordinator/idea_tree.py``
        - ``src/coordinator/convergence.py``
        - ``src/coordinator/tools/tree_ops.py``
        - ``src/coordinator/tools/executor_run.py``
        - ``src/coordinator/tools/git_ops.py``
"""

from __future__ import annotations

import difflib
import json
import random
from typing import Any

from corsi.algorithm.arbor.config import normalize_config, prepare, validate_loop
from corsi.algorithm.arbor.convergence import ConvergenceConfig, ConvergenceDetector
from corsi.algorithm.arbor.idea_tree import IdeaNode, IdeaTree
from corsi.algorithm.arbor.prompt_templates import EXECUTOR_GUIDANCE_TEMPLATE
from corsi.contracts.models import DiagnoseInput, DiagnosisReport, DiagnosticFinding, FilterInput
from corsi.kernel.batching import FAILURES
from corsi.kernel.dispatch.worker import decode, encode
from corsi.orchestration.context import runtime_seed
from corsi.orchestration.runtime import CallResult
from corsi.substrate.metering.llm_meter import BudgetExhausted

__all__ = ["ArborOrchestrator", "Orchestrator", "normalize_config", "prepare", "validate_loop"]
configurable_operators = ("diagnose", "optimize", "filter")
ALLOW_EXTENDED_READONLY_ROLES = True
RETIRES_ORCHESTRATOR_SEED = True


def _start_control(runtime, attempt: str, *, parent: str) -> None:
    try:
        runtime.start(attempt, parent=parent, control=True)
    except TypeError:
        runtime.start(attempt, parent=parent)


def _run_parallel_jobs(runtime, jobs, max_workers: int, submitter) -> dict[str, CallResult]:
    if not jobs:
        return {}
    limit = max(1, max_workers)
    queue = list(jobs)
    in_flight: dict[Any, str] = {}
    results: dict[str, CallResult] = {}
    while queue or in_flight:
        while queue and len(in_flight) < limit:
            job_id, payload = queue.pop(0)
            handle = submitter(job_id, payload)
            in_flight[handle] = job_id
        if not in_flight:
            break
        finished = runtime.wait_any(set(in_flight))
        job_id = in_flight.pop(finished)
        results[job_id] = finished.result()
    return results


def _primary_score(report: dict[str, Any], metric: str) -> float:
    raw = report["metrics"][metric]
    if isinstance(raw, dict):
        for key in ("mean", "value", "score"):
            if isinstance(raw.get(key), (int, float)):
                return float(raw[key])
    return float(raw)


def _extract_train_evidence(
    report: dict[str, Any],
    metric: str,
    direction: str,
    *,
    max_traces: int,
    max_trace_chars: int,
) -> dict[str, Any]:
    """Extract Train-only summary statistics and worst-first sample task evidence."""
    items = list(report.get("items") or ())
    graded = 0
    non_empty = 0
    rows: list[tuple[float, str, str]] = []

    for item in items:
        task_id = str(item.get("task_id") or "")
        status = str(item.get("status") or "")
        scores = item.get("scores") or {}
        score_val = scores.get(metric)
        if status == "graded" and isinstance(score_val, (int, float)):
            graded += 1
            numeric = float(score_val)
            sort_key = numeric if direction == "maximize" else -numeric
        else:
            numeric = None
            sort_key = float("-inf")

        output_text = ""
        feedback_text = ""
        calls = item.get("calls") or ()
        if calls:
            last_call = calls[-1]
            res = last_call.get("result") or {}
            if isinstance(res, dict):
                out = res.get("output")
                if isinstance(out, str):
                    output_text = out
                elif out is not None:
                    output_text = json.dumps(out, ensure_ascii=False)
                if output_text.strip():
                    non_empty += 1
        elif item.get("output"):
            output_text = str(item.get("output"))
            if output_text.strip():
                non_empty += 1

        public_fb = item.get("public_feedback")
        if isinstance(public_fb, dict):
            feedback_text = json.dumps(public_fb, ensure_ascii=False)
        elif public_fb is not None:
            feedback_text = str(public_fb)

        entry_lines = [
            f"- task={task_id} status={status} score={numeric if numeric is not None else 'N/A'}"
        ]
        if output_text:
            snippet = output_text.strip()
            if len(snippet) > max_trace_chars // 2:
                snippet = snippet[: max_trace_chars // 2] + "...[truncated]"
            entry_lines.append(f"  output: {snippet}")
        if feedback_text:
            fb_snip = feedback_text.strip()
            if len(fb_snip) > max_trace_chars // 2:
                fb_snip = fb_snip[: max_trace_chars // 2] + "...[truncated]"
            entry_lines.append(f"  public_feedback: {fb_snip}")
        rows.append((sort_key, task_id, "\n".join(entry_lines)))

    rows.sort(key=lambda pair: (pair[0], pair[1]))
    selected_text = "\n".join(row[2] for row in rows[:max_traces]) if rows else "(no Train items)"
    return {
        "score": _primary_score(report, metric),
        "graded_count": graded,
        "total_count": len(items),
        "non_empty_count": non_empty,
        "trace_excerpt": selected_text,
    }


def _mutation_from_edit(runtime, base_snapshot: str, cand_snap, receipt) -> tuple[dict[str, Any], Any]:
    cand_id = cand_snap.snapshot_id
    if cand_id == base_snapshot and not getattr(receipt, "tool_artifacts", ()):
        return {"snapshot_id": None, "diff": encode(())}, None
    diff_obj = runtime.state.diff(cand_id, against=base_snapshot)
    return {"snapshot_id": cand_id, "diff": encode(diff_obj.files)}, diff_obj


def _format_diff_summary(
    mutation: dict[str, Any],
    *,
    runtime: Any = None,
    before_id: str | None = None,
    after_id: str | None = None,
    max_chars: int = 4000,
) -> str:
    diff = mutation.get("diff") or ()
    if isinstance(diff, dict):
        diff = decode(diff)
    if not diff:
        return "(no file changes)"
    before_files = {}
    after_files = {}
    if before_id and after_id and hasattr(runtime, "view"):
        try:
            before_files = dict(runtime.view(before_id).files)
            after_files = dict(runtime.view(after_id).files)
        except Exception:
            before_files, after_files = {}, {}

    sections: list[str] = []
    used = 0
    for change in diff:
        if isinstance(change, dict):
            path = str(change.get("path", ""))
            kind = str(change.get("kind", "modified"))
        else:
            path = str(getattr(change, "path", ""))
            kind = str(getattr(change, "kind", "modified"))
        header = f"- [{kind}] {path}"
        patch_lines: list[str] = []
        if path in before_files or path in after_files:
            raw_before = before_files.get(path, b"")
            raw_after = after_files.get(path, b"")
            if hasattr(raw_before, "content"):
                raw_before = raw_before.content
            if hasattr(raw_after, "content"):
                raw_after = raw_after.content
            try:
                text_before = raw_before.decode("utf-8").splitlines()
                text_after = raw_after.decode("utf-8").splitlines()
                patch_lines = list(
                    difflib.unified_diff(
                        text_before,
                        text_after,
                        fromfile=f"before/{path}",
                        tofile=f"after/{path}",
                        lineterm="",
                        n=2,
                    )
                )
            except UnicodeDecodeError:
                patch_lines = []
        block = header if not patch_lines else header + "\n```diff\n" + "\n".join(patch_lines) + "\n```"
        remaining = max_chars - used
        if remaining <= 0:
            break
        if len(block) > remaining:
            block = block[:remaining] + "\n...[diff truncated]"
        sections.append(block)
        used += len(block)
    return "\n\n".join(sections)


def _parse_plan_json(report: DiagnosisReport) -> dict[str, Any]:
    if not report or not report.plan:
        return {}
    try:
        parsed = json.loads(report.plan)
        return parsed if isinstance(parsed, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def _select_smoke_tasks(train_tasks: tuple[str, ...], count: int, seed: int) -> tuple[str, ...]:
    if count <= 0 or count >= len(train_tasks):
        return tuple(train_tasks)
    rng = random.Random(seed)
    chosen = list(train_tasks)
    rng.shuffle(chosen)
    return tuple(sorted(chosen[:count]))


def _build_resume_context(node: IdeaNode) -> str:
    if node.attempt <= 1:
        return ""
    parts = [
        f"## Resuming a Prior Attempt (attempt {node.attempt})",
        (
            f"A previous executor attempt on node {node.id} ended without a valid score "
            f"(eval_status={node.eval_status or 'unknown'}). "
            "Diagnose the prior issue, repair the implementation faithfully along the same "
            "hypothesis direction, and produce clean, valid edits."
        ),
    ]
    if node.result:
        parts.append(f"### Prior Result\n{node.result.strip()}")
    if node.insight:
        parts.append(f"### Prior Insight\n{node.insight.strip()}")
    return "\n\n".join(parts)


def _build_executor_diagnosis(
    node: IdeaNode,
    tree: IdeaTree,
    base_snapshot: str,
    train_evidence: str,
    additional_context: str,
    resume_context: str,
) -> DiagnosisReport:
    ancestor_insights = tree.gather_ancestor_insights(node.id)
    guidance = EXECUTOR_GUIDANCE_TEMPLATE.format(
        node_id=node.id,
        depth=node.depth,
        attempt=node.attempt,
        hypothesis=node.hypothesis,
        primary_metric=str(tree.meta.get("primary_metric") or "score"),
        metric_direction=str(tree.meta.get("metric_direction") or "maximize"),
        baseline_score=tree.meta.get("baseline_score"),
        trunk_score=tree.meta.get("trunk_score"),
        ancestor_insights=(ancestor_insights + "\n\n") if ancestor_insights else "",
        additional_context_block=(
            f"## Coordinator Implementation Hints\n\n{additional_context}\n\n"
            if additional_context
            else ""
        ),
        resume_context_block=(resume_context + "\n\n") if resume_context else "",
    )
    full_plan = (
        guidance.strip()
        + "\n\n## Train (B_dev) Evidence on Current Trunk\n"
        + (train_evidence.strip() or "(no failure traces)")
    )
    finding = DiagnosticFinding(
        observation=f"Arbor hypothesis leaf {node.id} (depth={node.depth})",
        hypothesis=node.hypothesis,
        task_ids=(),
        paths=(),
        components=(),
        insufficient_evidence="",
    )
    return DiagnosisReport(
        parent_snapshot_id=base_snapshot,
        summary=f"Arbor Executor assignment for node {node.id}: {node.hypothesis[:180]}",
        findings=(finding,),
        plan=full_plan,
    )


def _apply_plan_to_tree(
    tree: IdeaTree,
    plan: dict[str, Any],
    *,
    config: dict[str, Any],
    slot_budget: int,
) -> tuple[list[tuple[IdeaNode, str]], list[str]]:
    """Apply Coordinator prune/add/select mutations with depth and deadlock guards."""
    pruned_summary: list[str] = []
    for item in plan.get("prune_nodes") or ():
        nid = str(item.get("node_id") or "").strip()
        reason = str(item.get("reason") or "Pruned by Coordinator").strip()
        node = tree.get_node(nid)
        if node is None or nid == tree.root_id or node.status == "merged":
            continue
        tree.prune_node(nid, reason=reason)
        pruned_summary.append(nid)

    temp_map: dict[str, str] = {}
    newly_added_ids: list[str] = []
    max_adds = max(1, int(config["branching_factor"])) * (
        max(1, int(config["max_tree_depth"])) if config["max_tree_depth"] is not None else 2
    )

    for raw in (plan.get("add_nodes") or ())[:max_adds]:
        if not isinstance(raw, dict):
            continue
        hyp = str(raw.get("hypothesis") or "").strip()
        if not hyp:
            continue
        raw_parent = str(raw.get("parent_id") or tree.root_id).strip() or tree.root_id
        parent_id = temp_map.get(raw_parent, raw_parent)
        if config["flat_tree_mode"]:
            parent_id = tree.root_id
        parent = tree.get_node(parent_id)
        if parent is None:
            parent_id = tree.root_id
            parent = tree.get_root()
        if tree.max_depth is not None and parent.depth + 1 > tree.max_depth:
            # Clamp one level up if Coordinator attempted to exceed max_depth
            if parent.parent_id is not None and tree.get_node(parent.parent_id) is not None:
                parent_id = parent.parent_id
            else:
                continue
        try:
            created = tree.add_child(
                parent_id,
                hyp,
                additional_context=str(raw.get("additional_context") or ""),
            )
        except ValueError:
            continue
        temp_id = str(raw.get("temp_id") or "").strip()
        if temp_id:
            temp_map[temp_id] = created.id
        newly_added_ids.append(created.id)

    # Deadlock guard: when max_depth > 1 and Coordinator only created shallow
    # direction nodes with no executable leaves, auto-expand shallow pending
    # nodes down to max_depth so Executors always have concrete leaves to run.
    if tree.max_depth is not None and not tree.get_executable_pending_leaves():
        shallow_pending = [
            n
            for n in tree.get_pending_leaves()
            if n.depth < tree.max_depth
        ]
        for shallow in shallow_pending[:slot_budget]:
            curr = shallow
            while curr.depth < tree.max_depth:
                curr = tree.add_child(
                    curr.id,
                    curr.hypothesis,
                    additional_context=curr.additional_context,
                )

    max_retries = int(config["max_retries"])
    executable_ids = {n.id for n in tree.get_executable_pending_leaves()}
    retryable_ids = {n.id for n in tree.get_retryable_nodes(max_retries)}
    eligible_ids = executable_ids | retryable_ids

    selected: list[tuple[IdeaNode, str]] = []
    seen: set[str] = set()
    for raw_sel in plan.get("select_nodes") or ():
        if len(selected) >= slot_budget:
            break
        raw_nid = str(raw_sel.get("node_id") or "").strip()
        nid = temp_map.get(raw_nid, raw_nid)
        if nid not in eligible_ids:
            # If Coordinator selected a depth-1 parent it just added, pick its first executable child
            parent_node = tree.get_node(nid)
            if parent_node is not None:
                child = next(
                    (c for c in tree.get_children(parent_node.id) if c.id in eligible_ids and c.id not in seen),
                    None,
                )
                if child is not None:
                    nid = child.id
        if nid in eligible_ids and nid not in seen:
            node = tree.get_node(nid)
            if node is not None:
                seen.add(nid)
                extra_ctx = str(raw_sel.get("additional_context") or node.additional_context).strip()
                selected.append((node, extra_ctx))

    # Deterministic fallback selection if Coordinator omitted select_nodes while not stopping
    if not selected and not plan.get("should_stop"):
        # Prefer newly added executable leaves across diverse parents first
        candidates = tree.get_executable_pending_leaves()
        new_set = set(newly_added_ids)
        candidates.sort(key=lambda n: (0 if n.id in new_set else 1, n.id))
        used_parents: set[str | None] = set()
        for pass_idx in (0, 1):
            for node in candidates:
                if len(selected) >= slot_budget:
                    break
                if node.id in seen:
                    continue
                if pass_idx == 0 and node.parent_id in used_parents:
                    continue
                seen.add(node.id)
                used_parents.add(node.parent_id)
                selected.append((node, node.additional_context))
        if not selected:
            for node in tree.get_retryable_nodes(max_retries):
                if len(selected) >= slot_budget:
                    break
                if node.id not in seen:
                    seen.add(node.id)
                    selected.append((node, node.additional_context))

    return selected, pruned_summary


def _evaluate_train_batch(runtime, items, max_workers: int, *, suffix: str, task_ids) -> dict[str, CallResult]:
    if max_workers <= 1 or len(items) == 1:
        results: dict[str, CallResult] = {}
        for item in items:
            attempt = item["attempt"]
            key = f"{attempt}:train:{suffix}" if suffix else f"{attempt}:train"
            try:
                report = runtime.evaluate(
                    key,
                    item["candidate_id"],
                    "train",
                    attempt=attempt,
                    task_ids=task_ids,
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
            f"{attempt}:train:{suffix}" if suffix else f"{attempt}:train",
            item["candidate_id"],
            "train",
            attempt=attempt,
            task_ids=task_ids,
        ),
    )


def _collect_state_snapshots(tree: IdeaTree, root: str) -> list[str]:
    snaps = {root}
    trunk = tree.meta.get("trunk_snapshot_id")
    if trunk:
        snaps.add(trunk)
    for node in tree.get_all_nodes():
        if node.code_ref:
            snaps.add(node.code_ref)
    return sorted(snaps)


class ArborOrchestrator:
    """Persistent Coordinator + isolated parallel Executor HTR loop."""

    @staticmethod
    def run(ctx):
        runtime = ctx.runtime
        config = normalize_config(dict(ctx.config))
        root = ctx.root
        metric = runtime.config["primary_metric"]
        if metric is None:
            raise ValueError("Arbor requires a declared primary metric")

        train_tasks = tuple(task.task_id for task in runtime.tasks if task.split == "train")
        val_tasks = tuple(task.task_id for task in runtime.tasks if task.split == "val")
        if not train_tasks or not val_tasks:
            raise ValueError("Arbor requires non-empty train and val splits")

        # ── Step 0: INIT (Baseline on Train B_dev and Val merge-gate B_test) ──
        baseline_train = runtime.evaluate("arbor:root:train", root, "train")
        if not baseline_train["complete"]:
            return runtime.finish_selected(runtime.stop_reason() or "baseline_failed", [], None)
        baseline_val = runtime.evaluate("baseline", root, "val")
        if not baseline_val["complete"]:
            return runtime.finish_selected(runtime.stop_reason() or "baseline_failed", [], None)

        direction = baseline_train["conditions"]["metrics"][metric]["direction"]
        root_train_score = _primary_score(baseline_train, metric)
        root_val_score = _primary_score(baseline_val, metric)

        if runtime.max_attempts == 0:
            return runtime.finish_selected(
                "evaluation_only",
                [root],
                root,
                selected_evaluation="baseline",
            )

        start_round, imported = runtime.import_round("arbor")
        if imported:
            state = dict(imported)
            tree = IdeaTree.from_dict(state["tree"])
        else:
            root_node = IdeaNode(
                id="ROOT",
                parent_id=None,
                depth=0,
                hypothesis=str(
                    runtime.config.get("objective")
                    or "Optimize the visible artifact to maximize held-out benchmark performance."
                ),
                status="merged",
                score=root_train_score,
                test_score=root_val_score,
                code_ref=root,
                eval_id="arbor:root:train",
                val_eval_id="baseline",
                eval_status="scored",
            )
            tree = IdeaTree(
                root_node,
                max_depth=config["max_tree_depth"],
                meta={
                    "baseline_score": root_train_score,
                    "trunk_score": root_train_score,
                    "val_baseline_score": root_val_score,
                    "val_trunk_score": root_val_score,
                    "trunk_snapshot_id": root,
                    "trunk_train_eval_id": "arbor:root:train",
                    "trunk_val_eval_id": "baseline",
                    "metric_direction": direction,
                    "primary_metric": metric,
                },
            )
            state = {
                "tree": tree.to_dict(),
                "completion_order": [],
                "attempts_used": 0,
                "pending_intervention": "",
                "stop_requested": False,
                "stop_reason": "",
                "eval_ids": ["arbor:root:train", "baseline"],
            }

        conv_cfg = ConvergenceConfig.from_orchestrator_config(config)
        max_rounds = max(config["max_cycles"] * 2, runtime.max_attempts * 2, 1)
        reason = "max_cycles"

        for round_zero in runtime.rounds("arbor", start_round, limit=max_rounds):
            round_idx = round_zero + 1
            if state.get("stop_requested"):
                reason = state.get("stop_reason") or "coordinator_stop"
                break

            stop = runtime.stop_reason()
            if stop:
                reason = stop
                break

            completed = tree.completed_cycles()
            if completed >= config["max_cycles"]:
                reason = "max_cycles"
                break

            remaining_attempts = runtime.max_attempts - int(state["attempts_used"])
            if remaining_attempts <= 0:
                reason = "attempt_limit"
                break

            remaining_cycles = config["max_cycles"] - completed
            slot_budget = min(config["max_workers"], remaining_cycles, remaining_attempts)
            trunk_id = tree.meta["trunk_snapshot_id"]
            trunk_train_eval_id = tree.meta["trunk_train_eval_id"]
            trunk_train_report = runtime.evaluation_report(trunk_train_eval_id)
            trunk_evidence = _extract_train_evidence(
                trunk_train_report,
                metric,
                direction,
                max_traces=config["max_traces_per_candidate"],
                max_trace_chars=config["max_trace_chars"],
            )

            try:
                # ── Steps 1-3: OBSERVE + IDEATE + SELECT ───────────────────
                plan_attempt = f"attempt-{round_idx}-plan"
                _start_control(runtime, plan_attempt, parent=trunk_id)
                plan_request = DiagnoseInput(
                    parent=runtime.state.view(trunk_id),
                    rollout=trunk_train_report,
                    stage_notes={
                        "round_idx": round_idx,
                        "completed_cycles": completed,
                        "max_cycles": config["max_cycles"],
                        "remaining_attempts": remaining_attempts,
                        "max_tree_depth": tree.max_depth,
                        "flat_tree_mode": config["flat_tree_mode"],
                        "branching_factor": config["branching_factor"],
                        "slot_budget": slot_budget,
                        "primary_metric": metric,
                        "metric_direction": direction,
                        "merge_threshold": config["merge_threshold"],
                        "merge_threshold_mode": config["merge_threshold_mode"],
                        "skills_enabled": config["skills_enabled"],
                        "coordinator_max_attempts": config["coordinator_max_attempts"],
                        "max_evidence_chars": config["max_evidence_chars"],
                        "tree_compact": tree.to_compact_summary(),
                        "tree_constraints": tree.get_constraints_block(),
                        "convergence_intervention": state.get("pending_intervention") or "",
                        "train_evidence": trunk_evidence["trace_excerpt"],
                        "objective": runtime.config.get("objective")
                        or "Improve reusable task solving on Train evidence.",
                    },
                )
                plan_report = runtime.compute(
                    f"{plan_attempt}:diagnose",
                    runtime.operator_spec("diagnose"),
                    request=plan_request,
                    target_snapshot_id=trunk_id,
                    slot="diagnose",
                    role="diagnose",
                )
                runtime.finish_attempt(
                    plan_attempt,
                    "no_change",
                    f"Arbor round {round_idx} plan completed",
                    parent=trunk_id,
                )
            except BudgetExhausted as exc:
                reason = str(exc)
                break
            except FAILURES as exc:
                runtime.fail(plan_attempt, str(exc))
                reason = "coordinator_failed"
                break

            plan = _parse_plan_json(plan_report)
            selected_leaves, _ = _apply_plan_to_tree(
                tree,
                plan,
                config=config,
                slot_budget=slot_budget,
            )

            if plan.get("should_stop") and not selected_leaves:
                state["tree"] = tree.to_dict()
                state["stop_requested"] = True
                state["stop_reason"] = "coordinator_stop"
                runtime.commit_round("arbor", round_zero, state, _collect_state_snapshots(tree, root))
                reason = "coordinator_stop"
                break

            if not selected_leaves:
                state["tree"] = tree.to_dict()
                state["stop_requested"] = True
                state["stop_reason"] = "frontier_exhausted"
                runtime.commit_round("arbor", round_zero, state, _collect_state_snapshots(tree, root))
                reason = "frontier_exhausted"
                break

            # ── Step 4: DISPATCH (Parallel Isolated Executors) ─────────────
            stage_items: list[dict[str, Any]] = []
            for slot, (node, extra_ctx) in enumerate(selected_leaves, 1):
                is_resume = node.status == "needs_retry"
                if is_resume:
                    node.attempt += 1
                    base_snapshot = node.code_ref or trunk_id
                else:
                    base_snapshot = trunk_id
                node.status = "running"
                attempt_id = f"attempt-{round_idx}-{slot}"
                state["attempts_used"] = int(state["attempts_used"]) + 1
                runtime.start(attempt_id, parent=base_snapshot)

                resume_ctx_text = _build_resume_context(node) if is_resume else ""
                exec_diag = _build_executor_diagnosis(
                    node,
                    tree,
                    base_snapshot,
                    trunk_evidence["trace_excerpt"],
                    extra_ctx,
                    resume_ctx_text,
                )
                stage_items.append(
                    {
                        "attempt": attempt_id,
                        "slot": slot,
                        "node": node,
                        "base_snapshot": base_snapshot,
                        "diagnosis": exec_diag,
                    }
                )

            try:
                # 4a. Optimize (parallel when max_workers > 1)
                mutated: list[dict[str, Any]] = []
                max_workers = min(config["max_workers"], len(stage_items))
                optimize_spec = runtime.operator_spec("optimize")
                if max_workers <= 1 or len(stage_items) == 1:
                    opt_results = {}
                    for item in stage_items:
                        attempt_id = item["attempt"]
                        try:
                            val = runtime.edit(
                                f"{attempt_id}:optimize",
                                item["base_snapshot"],
                                optimize_spec,
                                request=item["diagnosis"],
                                origin_parent_id=item["base_snapshot"],
                                slot="optimize",
                            )
                            opt_results[attempt_id] = CallResult(f"{attempt_id}:optimize", value=val)
                        except BudgetExhausted as exc:
                            opt_results[attempt_id] = CallResult(f"{attempt_id}:optimize", error=exc)
                        except FAILURES as exc:
                            opt_results[attempt_id] = CallResult(f"{attempt_id}:optimize", error=exc)
                else:
                    opt_results = _run_parallel_jobs(
                        runtime,
                        [(item["attempt"], item) for item in stage_items],
                        max_workers,
                        lambda attempt_id, item, spec=optimize_spec: runtime.submit_edit(
                            f"{attempt_id}:optimize",
                            item["base_snapshot"],
                            spec,
                            request=item["diagnosis"],
                            origin_parent_id=item["base_snapshot"],
                            slot="optimize",
                        ),
                    )

                for item in stage_items:
                    attempt_id = item["attempt"]
                    node = item["node"]
                    res = opt_results[attempt_id]
                    if res.failed:
                        if isinstance(res.error, BudgetExhausted):
                            raise res.error
                        runtime.fail(attempt_id, str(res.error))
                        tree.update_node(
                            node.id,
                            status="needs_retry",
                            eval_status="failed_to_run",
                            result=f"Executor optimize error: {res.error}",
                            insight=f"Implementation failed before evaluation: {res.error}",
                        )
                        continue
                    cand_snap, receipt = res.value
                    mutation, diff_obj = _mutation_from_edit(runtime, item["base_snapshot"], cand_snap, receipt)
                    cand_id = mutation["snapshot_id"]
                    if cand_id is None:
                        runtime.finish_attempt(
                            attempt_id,
                            "no_change",
                            f"Arbor Executor produced no edits for node {node.id}",
                            parent=item["base_snapshot"],
                        )
                        tree.update_node(
                            node.id,
                            status="needs_retry",
                            eval_status="failed_to_run",
                            result="Executor produced no artifact changes.",
                            insight="Hypothesis was not materialized into code edits.",
                        )
                        continue
                    runtime.record_candidate(
                        attempt_id,
                        item["base_snapshot"],
                        mutation,
                        trunk_train_report,
                        reference_evaluations=[trunk_train_eval_id],
                    )
                    item["mutation"] = mutation
                    item["diff_obj"] = diff_obj
                    item["candidate_id"] = cand_id
                    mutated.append(item)

                # 4b. Filter (Scope / resource guard)
                passed_filter: list[dict[str, Any]] = []
                if mutated:
                    filter_spec = runtime.operator_spec("filter")
                    if max_workers <= 1 or len(mutated) == 1:
                        flt_results = {}
                        for item in mutated:
                            attempt_id = item["attempt"]
                            try:
                                val = runtime.compute(
                                    f"{attempt_id}:filter",
                                    filter_spec,
                                    request=FilterInput(
                                        parent=runtime.state.view(item["base_snapshot"]),
                                        candidate=runtime.state.view(item["candidate_id"]),
                                        diff=item["diff_obj"],
                                        rollout=trunk_train_report,
                                    ),
                                    target_snapshot_id=item["candidate_id"],
                                    slot="filter",
                                    role="filter",
                                )
                                flt_results[attempt_id] = CallResult(f"{attempt_id}:filter", value=val)
                            except BudgetExhausted as exc:
                                flt_results[attempt_id] = CallResult(f"{attempt_id}:filter", error=exc)
                            except FAILURES as exc:
                                flt_results[attempt_id] = CallResult(f"{attempt_id}:filter", error=exc)
                    else:
                        def _submit_flt(attempt_id, item, ref_report=trunk_train_report, spec=filter_spec):
                            return runtime.submit_compute(
                                f"{attempt_id}:filter",
                                spec,
                                request=FilterInput(
                                    parent=runtime.state.view(item["base_snapshot"]),
                                    candidate=runtime.state.view(item["candidate_id"]),
                                    diff=item["diff_obj"],
                                    rollout=ref_report,
                                ),
                                target_snapshot_id=item["candidate_id"],
                                slot="filter",
                                role="filter",
                            )

                        flt_results = _run_parallel_jobs(
                            runtime,
                            [(item["attempt"], item) for item in mutated],
                            max_workers,
                            _submit_flt,
                        )

                    for item in mutated:
                        attempt_id = item["attempt"]
                        node = item["node"]
                        res = flt_results[attempt_id]
                        if res.failed:
                            if isinstance(res.error, BudgetExhausted):
                                raise res.error
                            runtime.fail(attempt_id, str(res.error))
                            tree.update_node(
                                node.id,
                                status="needs_retry",
                                eval_status="failed_to_run",
                                code_ref=item["candidate_id"],
                                result=f"Filter error: {res.error}",
                                insight=f"Filter raised error: {res.error}",
                            )
                            continue
                        decision = res.value
                        if not decision.accepted:
                            runtime.finish_attempt(
                                attempt_id,
                                "rejected_filter",
                                decision.reason,
                                parent=item["base_snapshot"],
                                candidate=item["candidate_id"],
                            )
                            tree.update_node(
                                node.id,
                                status="needs_retry",
                                eval_status="failed_to_run",
                                code_ref=item["candidate_id"],
                                result=f"Rejected by filter: {decision.reason}",
                                insight=f"Candidate violated filter guard: {decision.reason}",
                            )
                            continue
                        passed_filter.append(item)

                # 4c. Optional Smoke Check on Train subset
                ready_for_train: list[dict[str, Any]] = []
                if passed_filter and config["smoke_eval_size"] > 0:
                    smoke_tasks = _select_smoke_tasks(
                        train_tasks,
                        config["smoke_eval_size"],
                        runtime_seed(runtime, config) + round_idx * 997,
                    )
                    smoke_results = _evaluate_train_batch(
                        runtime, passed_filter, max_workers, suffix="smoke", task_ids=smoke_tasks
                    )
                    for item in passed_filter:
                        attempt_id = item["attempt"]
                        node = item["node"]
                        res = smoke_results[attempt_id]
                        if res.failed:
                            if isinstance(res.error, BudgetExhausted):
                                raise res.error
                            runtime.fail(attempt_id, str(res.error))
                            tree.update_node(
                                node.id,
                                status="needs_retry",
                                eval_status="failed_to_run",
                                code_ref=item["candidate_id"],
                                result=f"Smoke check failed: {res.error}",
                                insight=f"Implementation crashed during smoke check: {res.error}",
                            )
                            continue
                        smoke_report = res.value
                        smoke_ev = _extract_train_evidence(
                            smoke_report,
                            metric,
                            direction,
                            max_traces=config["smoke_eval_size"],
                            max_trace_chars=config["max_trace_chars"],
                        )
                        if (
                            not smoke_report["complete"]
                            or smoke_ev["graded_count"] == 0
                            or smoke_ev["non_empty_count"] < config["smoke_min_non_empty"]
                        ):
                            reason_msg = (
                                f"Smoke check failed: graded={smoke_ev['graded_count']}, "
                                f"non_empty={smoke_ev['non_empty_count']}/{config['smoke_min_non_empty']}"
                            )
                            runtime.finish_attempt(
                                attempt_id,
                                "rejected_filter",
                                reason_msg,
                                parent=item["base_snapshot"],
                                candidate=item["candidate_id"],
                            )
                            tree.update_node(
                                node.id,
                                status="needs_retry",
                                eval_status="failed_to_run",
                                code_ref=item["candidate_id"],
                                result=reason_msg,
                                insight="Candidate failed quick sanity check before full Train evaluation.",
                            )
                            continue
                        ready_for_train.append(item)
                else:
                    ready_for_train = list(passed_filter)

                # 4d. Full Train (B_dev) Evaluation
                executed_items: list[dict[str, Any]] = []
                if ready_for_train:
                    train_results = _evaluate_train_batch(
                        runtime, ready_for_train, max_workers, suffix="", task_ids=None
                    )
                    for item in ready_for_train:
                        attempt_id = item["attempt"]
                        node = item["node"]
                        res = train_results[attempt_id]
                        if res.failed:
                            if isinstance(res.error, BudgetExhausted):
                                raise res.error
                            runtime.fail(attempt_id, str(res.error))
                            tree.update_node(
                                node.id,
                                status="needs_retry",
                                eval_status="failed_to_run",
                                code_ref=item["candidate_id"],
                                result=f"Train evaluation error: {res.error}",
                                insight=f"Train evaluation raised error: {res.error}",
                            )
                            continue
                        report = res.value
                        if not report["complete"]:
                            runtime.fail(attempt_id, "Incomplete Train evaluation")
                            tree.update_node(
                                node.id,
                                status="needs_retry",
                                eval_status="failed_to_run",
                                code_ref=item["candidate_id"],
                                result="Train evaluation did not complete.",
                                insight="Incomplete Train evaluation; eligible for retry.",
                            )
                            continue
                        ev = _extract_train_evidence(
                            report,
                            metric,
                            direction,
                            max_traces=config["max_traces_per_candidate"],
                            max_trace_chars=config["max_trace_chars"],
                        )
                        train_eval_id = f"{attempt_id}:train"
                        if train_eval_id not in state["eval_ids"]:
                            state["eval_ids"].append(train_eval_id)
                        task_scores = {
                            str(row["task_id"]): float(row["scores"][metric])
                            for row in report.get("items") or ()
                            if row.get("task_id") and isinstance((row.get("scores") or {}).get(metric), (int, float))
                        }
                        runtime.state.attach_rollout_scores(
                            train_eval_id,
                            item["candidate_id"],
                            train_metrics={metric: float(ev["score"])},
                            train_task_scores=task_scores,
                            failed=False,
                        )
                        item["train_report"] = report
                        item["train_eval_id"] = train_eval_id
                        item["train_evidence"] = ev
                        tree.update_node(
                            node.id,
                            status="done",
                            score=ev["score"],
                            code_ref=item["candidate_id"],
                            eval_id=train_eval_id,
                            eval_status="scored",
                        )
                        executed_items.append(item)

                # ── Step 5: DISTILL + BACKPROPAGATE + CONVERGENCE ──────────
                trunk_score_before = float(tree.meta["trunk_score"])
                for item in executed_items:
                    attempt_id = item["attempt"]
                    node = item["node"]
                    ev = item["train_evidence"]
                    signed_gain = tree.score_delta(ev["score"], trunk_score_before)
                    distill_attempt = f"attempt-{round_idx}-distill-{item['slot']}"
                    _start_control(runtime, distill_attempt, parent=item["candidate_id"])
                    distill_request = {
                        "mode": "llm_distill",
                        "parent": runtime.state.view(item["candidate_id"]),
                        "parent_id": item["base_snapshot"],
                        "evidence_ids": (item["candidate_id"],),
                        "kind": "pattern" if signed_gain > 0 else "pitfall",
                        "node_id": node.id,
                        "hypothesis": node.hypothesis,
                        "ancestor_insights": tree.gather_ancestor_insights(node.id),
                        "diff_summary": _format_diff_summary(
                            item["mutation"],
                            runtime=runtime,
                            before_id=item["base_snapshot"],
                            after_id=item["candidate_id"],
                        ),
                        "primary_metric": metric,
                        "metric_direction": direction,
                        "trunk_score": trunk_score_before,
                        "candidate_score": ev["score"],
                        "signed_gain": round(signed_gain, 6),
                        "graded_count": ev["graded_count"],
                        "total_count": ev["total_count"],
                        "trace_excerpt": ev["trace_excerpt"],
                        "coordinator_max_attempts": config["coordinator_max_attempts"],
                    }
                    try:
                        insights = runtime.compute(
                            f"{distill_attempt}:distiller",
                            runtime.operator_spec("distiller"),
                            request=distill_request,
                            target_snapshot_id=item["candidate_id"],
                            slot="distiller",
                            role="distiller",
                        )
                    except FAILURES:
                        insights = ()
                    runtime.finish_attempt(
                        distill_attempt,
                        "no_change",
                        f"Arbor distill node {node.id} completed",
                        parent=item["candidate_id"],
                        require_parent_evaluation=False,
                    )

                    factual_result = (
                        f"Train {metric}={ev['score']:.4f} vs trunk={trunk_score_before:.4f} "
                        f"(gain={signed_gain:+.4f})."
                    )
                    causal_insight = (
                        insights[0].summary
                        if isinstance(insights, tuple) and insights and getattr(insights[0], "summary", "")
                        else factual_result
                    )
                    tree.update_node(node.id, result=factual_result, insight=causal_insight)
                    runtime.retain_update(
                        attempt_id,
                        item["base_snapshot"],
                        item["candidate_id"],
                        f"Arbor evaluated node {node.id} (train={ev['score']:.4f}, gain={signed_gain:+.4f})",
                    )

                # Bottom-up insight propagation along path(ROOT -> n)
                if executed_items and config["enable_insight_propagation"]:
                    prop_attempt = f"attempt-{round_idx}-propagate"
                    _start_control(runtime, prop_attempt, parent=trunk_id)
                    for item in executed_items:
                        node = item["node"]
                        ancestors = tree.get_path_to_root(node.id)[1:]
                        for ancestor in ancestors:
                            children = tree.get_children(ancestor.id)
                            child_parts = []
                            for child in children:
                                if child.insight:
                                    s_str = f" (train={child.score:.4f})" if child.score is not None else ""
                                    child_parts.append(
                                        f"- [{child.id}, {child.status}{s_str}]: {child.insight}"
                                    )
                            if not child_parts:
                                continue
                            prop_request = {
                                "parent": runtime.state.view(trunk_id),
                                "ancestor_id": ancestor.id,
                                "ancestor_hypothesis": ancestor.hypothesis,
                                "children_insights": "\n".join(child_parts),
                            }
                            try:
                                prop_report = runtime.compute(
                                    f"{prop_attempt}:{node.id}:{ancestor.id}",
                                    runtime.operator_spec("propagator"),
                                    request=prop_request,
                                    target_snapshot_id=trunk_id,
                                    slot="propagator",
                                    role="propagator",
                                )
                                summary_text = (prop_report.plan or "").strip()
                                if summary_text:
                                    tree.update_node(ancestor.id, insight=summary_text)
                            except FAILURES:
                                continue
                    runtime.finish_attempt(
                        prop_attempt,
                        "no_change",
                        f"Arbor round {round_idx} insight backpropagation completed",
                        parent=trunk_id,
                    )

                # Convergence check
                detector = ConvergenceDetector(
                    tree,
                    conv_cfg,
                    completion_order=list(state["completion_order"]),
                )
                latest_signal = None
                for item in executed_items:
                    sig = detector.on_experiment_complete(item["node"].id)
                    if sig is not None:
                        latest_signal = sig
                state["completion_order"] = detector.completion_order
                intervention_text = (
                    detector.format_intervention(latest_signal) if latest_signal is not None else ""
                )
                state["pending_intervention"] = intervention_text

                # ── Step 6: DECIDE (Held-out Validation Merge Gate + Prune + Stop) ──
                merge_gate_summary = "No candidate cleared the Train merge_threshold this round."
                if executed_items:
                    best_item = max(
                        executed_items,
                        key=lambda it, _base=trunk_score_before: (
                            tree.score_delta(it["node"].score, _base),
                            -it["slot"],
                        ),
                    )
                    best_node = best_item["node"]
                    if tree.meets_merge_threshold(
                        best_node.score,
                        trunk_score_before,
                        threshold=config["merge_threshold"],
                        mode=config["merge_threshold_mode"],
                    ):
                        val_eval_id = f"{best_item['attempt']}:val"
                        val_report = runtime.evaluate(
                            val_eval_id,
                            best_item["candidate_id"],
                            "val",
                            attempt=best_item["attempt"],
                        )
                        if val_report["complete"]:
                            if val_eval_id not in state["eval_ids"]:
                                state["eval_ids"].append(val_eval_id)
                            val_score = _primary_score(val_report, metric)
                            prev_val_trunk = float(tree.meta["val_trunk_score"])
                            tree.update_node(
                                best_node.id,
                                test_score=val_score,
                                val_eval_id=val_eval_id,
                            )
                            if tree.is_improvement(val_score, prev_val_trunk):
                                tree.update_node(best_node.id, status="merged")
                                tree.meta["trunk_score"] = best_node.score
                                tree.meta["val_trunk_score"] = val_score
                                tree.meta["trunk_snapshot_id"] = best_item["candidate_id"]
                                tree.meta["trunk_train_eval_id"] = best_item["train_eval_id"]
                                tree.meta["trunk_val_eval_id"] = val_eval_id
                                runtime.retain(
                                    f"arbor-r{round_idx}:retain",
                                    best_item["candidate_id"],
                                    parents=(best_item["base_snapshot"],),
                                    kind="promoted",
                                    evidence_ids=(best_item["train_eval_id"], val_eval_id),
                                    reason=f"Merged node {best_node.id} into trunk",
                                )
                                runtime.activate(
                                    best_item["candidate_id"],
                                    key=f"arbor-r{round_idx}:activate",
                                )
                                merge_gate_summary = (
                                    f"MERGED node {best_node.id} into trunk: "
                                    f"Train {trunk_score_before:.4f} -> {best_node.score:.4f}, "
                                    f"Held-out Val {prev_val_trunk:.4f} -> {val_score:.4f}."
                                )
                            else:
                                reject_note = (
                                    f"Held-out merge gate rejected: Val {val_score:.4f} did not "
                                    f"improve over trunk Val {prev_val_trunk:.4f}."
                                )
                                tree.update_node(
                                    best_node.id,
                                    result=(best_node.result + " " + reject_note).strip(),
                                )
                                merge_gate_summary = (
                                    f"REJECTED MERGE for node {best_node.id}: "
                                    f"Train={best_node.score:.4f} beat threshold over {trunk_score_before:.4f}, "
                                    f"but Held-out Val={val_score:.4f} did not exceed trunk Val={prev_val_trunk:.4f} "
                                    "(possible overfitting to Train)."
                                )

                # Coordinator Decide / Prune / Stop
                new_trunk_id = tree.meta["trunk_snapshot_id"]
                round_outcome_lines = []
                for item in stage_items:
                    n = item["node"]
                    sc = f"{n.score:.4f}" if n.score is not None else "N/A"
                    vs = f", val={n.test_score:.4f}" if n.test_score is not None else ""
                    round_outcome_lines.append(
                        f"- Node {n.id} [{n.status}] (train={sc}{vs}): {n.result or n.hypothesis[:120]}"
                    )

                decide_attempt = f"attempt-{round_idx}-decide"
                _start_control(runtime, decide_attempt, parent=new_trunk_id)
                decide_request = {
                    "parent": runtime.state.view(new_trunk_id),
                    "round_idx": round_idx,
                    "completed_cycles": tree.completed_cycles(),
                    "max_cycles": config["max_cycles"],
                    "remaining_attempts": max(0, runtime.max_attempts - int(state["attempts_used"])),
                    "primary_metric": metric,
                    "metric_direction": direction,
                    "trunk_score": tree.meta.get("trunk_score"),
                    "val_trunk_score": tree.meta.get("val_trunk_score"),
                    "round_outcomes": "\n".join(round_outcome_lines) or "(none)",
                    "merge_gate_summary": merge_gate_summary,
                    "tree_compact": tree.to_compact_summary(),
                    "convergence_intervention": intervention_text,
                    "coordinator_max_attempts": config["coordinator_max_attempts"],
                }
                try:
                    decide_report = runtime.compute(
                        f"{decide_attempt}:decider",
                        runtime.operator_spec("decider"),
                        request=decide_request,
                        target_snapshot_id=new_trunk_id,
                        slot="decider",
                        role="decider",
                    )
                    decision = _parse_plan_json(decide_report)
                except FAILURES:
                    decision = {"prune_nodes": [], "should_stop": False, "stop_reason": ""}
                runtime.finish_attempt(
                    decide_attempt,
                    "no_change",
                    f"Arbor round {round_idx} decide completed",
                    parent=new_trunk_id,
                )

                for prune_item in decision.get("prune_nodes") or ():
                    nid = str(prune_item.get("node_id") or "").strip()
                    p_reason = str(prune_item.get("reason") or "Falsified by experimental evidence").strip()
                    node_obj = tree.get_node(nid)
                    if node_obj is None or nid == tree.root_id or node_obj.status == "merged":
                        continue
                    tree.prune_node(nid, reason=p_reason)

                should_stop = bool(decision.get("should_stop", False))
                stop_note = str(decision.get("stop_reason") or "").strip()
                if should_stop:
                    state["stop_requested"] = True
                    state["stop_reason"] = (
                        "convergence_stop"
                        if (latest_signal is not None and latest_signal.level == "stop")
                        else "coordinator_stop"
                    )
                elif latest_signal is not None and latest_signal.level == "stop" and not stop_note:
                    state["stop_requested"] = True
                    state["stop_reason"] = "convergence_stop"

                state["tree"] = tree.to_dict()
                runtime.commit_round("arbor", round_zero, state, _collect_state_snapshots(tree, root))
                runtime.record(
                    f"arbor:round:{round_idx}:tree_markdown",
                    {"markdown": tree.to_markdown()},
                )

            except BudgetExhausted as exc:
                state["tree"] = tree.to_dict()
                reason = str(exc)
                break

        if reason == "max_cycles" and runtime.stop_reason() == "deadline":
            reason = "deadline"

        selected_snapshot = tree.meta["trunk_snapshot_id"]
        selected_val_eval = tree.meta["trunk_val_eval_id"]
        runtime.promote(selected_snapshot, key="arbor:promotion")

        versions = _collect_state_snapshots(tree, root)
        return runtime.finish_selected(
            reason,
            versions,
            selected_snapshot,
            selected_evaluation=selected_val_eval,
            arbor_completed_cycles=tree.completed_cycles(),
            arbor_total_nodes=len(tree.get_all_nodes()),
            arbor_merged_nodes=len(tree.get_nodes_by_status("merged")),
            arbor_pruned_nodes=len(tree.get_nodes_by_status("pruned")),
        )


Orchestrator = ArborOrchestrator
