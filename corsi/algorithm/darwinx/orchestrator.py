# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DarwinX population-selection harness evolution orchestrator for CO-RSI.

Paper:
    DarwinX: Evolving Agent Harnesses Through Natural Selection
    (Yifan Zhang, Yutong Dai, Juntao Tan, Luyu Yang, ..., Zeyuan Chen,
    2026, arXiv:2608.07545v1)

Reference repository:
    URL: https://github.com/SalesforceAIResearch/Beagle
    Version: v0.0.2 (commit 73e112f892aefe6226e4ee7723f23ae849eeb13f, 2026-09-17, Apache-2.0)
    Core reference files:
        - ``beagle/algorithms/darwinx/algorithm.py``
        - ``beagle/algorithms/darwinx/_launch.py``
        - ``beagle/algorithms/darwinx/vendor/evolve/pipeline.py``
        - ``beagle/algorithms/darwinx/vendor/evolve/parent_selection.py``
        - ``beagle/algorithms/darwinx/vendor/evolve/preserve_extend.py``
        - ``beagle/algorithms/darwinx/vendor/evolve/reasoned_verdict.py``
        - ``beagle/algorithms/darwinx/vendor/evolve/merge_selection.py``
        - ``beagle/algorithms/darwinx/vendor/evolve/merge_pipeline.py``
"""

from __future__ import annotations

import contextlib
import difflib
import json
from typing import Any

from corsi.algorithm.darwinx.archive import (
    DarwinXArchive,
    DarwinXNode,
    build_fixed_panel,
    classify_node,
)
from corsi.algorithm.darwinx.config import normalize_config, prepare, validate_loop
from corsi.algorithm.darwinx.guards import (
    HarnessComplexity,
    build_preserve_extend_contract,
    build_routed_code_contract,
    build_self_contrast_block,
    build_specialist_contract,
    classify_diff_surface,
    diff_line_counts,
    extract_trial_records_from_report,
    format_complexity_delta,
    is_complexity_reduced,
    measure_complexity,
    scan_anti_cheat,
    scan_locality,
    scan_overfitting,
    specialist_preserved,
    summarize_failure_themes,
    summarize_task_deltas,
    tier_tasks,
)
from corsi.contracts.models import DiagnoseInput, DiagnosisReport, DiagnosticFinding, FilterInput
from corsi.kernel.batching import FAILURES
from corsi.kernel.dispatch.worker import encode
from corsi.orchestration.context import runtime_seed
from corsi.orchestration.runtime import CallResult
from corsi.substrate.metering.llm_meter import BudgetExhausted

__all__ = ["DarwinXOrchestrator", "Orchestrator", "normalize_config", "prepare", "validate_loop"]
configurable_operators = ("select", "diagnose", "optimize", "filter")
ALLOW_EXTENDED_READONLY_ROLES = True
RETIRES_ORCHESTRATOR_SEED = True


def _start_control(runtime, attempt: str, *, parent: str) -> None:
    try:
        runtime.start(attempt, parent=parent, control=True)
    except TypeError:
        runtime.start(attempt, parent=parent)


def _drain_handles(runtime, in_flight: dict[Any, Any]) -> None:
    """Drain all outstanding cooperative handles so coordinator idle checks never fail."""
    while in_flight:
        finished = runtime.wait_any(set(in_flight))
        in_flight.pop(finished, None)
        with contextlib.suppress(Exception):
            finished.result()


def _run_parallel_jobs(
    runtime,
    jobs,
    max_workers: int,
    submitter,
    *,
    sequential_fallback=None,
) -> dict[str, CallResult]:
    if not jobs:
        return {}
    limit = max(1, max_workers)
    queue = list(jobs)
    payload_by_id = dict(jobs)
    in_flight: dict[Any, str] = {}
    results: dict[str, CallResult] = {}
    fallback_ids: list[str] = []
    try:
        while queue or in_flight:
            while queue and len(in_flight) < limit:
                job_id, payload = queue.pop(0)
                try:
                    handle = submitter(job_id, payload)
                except ValueError as exc:
                    if sequential_fallback is not None and "managed cooperative runner" in str(exc):
                        fallback_ids.append(job_id)
                        fallback_ids.extend(jid for jid, _ in queue)
                        queue.clear()
                        break
                    raise
                in_flight[handle] = job_id
            if fallback_ids:
                fallback_ids.extend(in_flight.values())
                _drain_handles(runtime, in_flight)
                break
            if not in_flight:
                break
            finished = runtime.wait_any(set(in_flight))
            job_id = in_flight.pop(finished)
            try:
                results[job_id] = finished.result()
            except ValueError as exc:
                if sequential_fallback is not None and "managed cooperative runner" in str(exc):
                    fallback_ids.append(job_id)
                    fallback_ids.extend(in_flight.values())
                    fallback_ids.extend(jid for jid, _ in queue)
                    queue.clear()
                    _drain_handles(runtime, in_flight)
                    break
                raise
    except BaseException:
        _drain_handles(runtime, in_flight)
        raise

    if fallback_ids and sequential_fallback is not None:
        for job_id in dict.fromkeys(fallback_ids):
            if job_id in results:
                continue
            try:
                value = sequential_fallback(job_id, payload_by_id[job_id])
                results[job_id] = CallResult(key=job_id, value=value, error=None)
            except Exception as exc:
                results[job_id] = CallResult(key=job_id, value=None, error=exc)
    return results


def _mutation_from_edit(runtime, base_snapshot: str, cand_snap, receipt) -> tuple[dict[str, Any], Any]:
    cand_id = cand_snap.snapshot_id
    if cand_id == base_snapshot and not getattr(receipt, "tool_artifacts", ()):
        return {"snapshot_id": None, "diff": encode(())}, None
    diff_obj = runtime.state.diff(cand_id, against=base_snapshot)
    return {"snapshot_id": cand_id, "diff": encode(diff_obj.files)}, diff_obj


def _primary_score(report: dict[str, Any], metric: str) -> float:
    raw = report["metrics"][metric]
    if isinstance(raw, dict):
        for key in ("mean", "value", "score"):
            val = raw.get(key)
            if isinstance(val, (int, float)):
                return float(val)
    return float(raw)


def _is_better_score(score_a: float, score_b: float, direction: str) -> bool:
    return score_a > score_b if direction == "maximize" else score_a < score_b


def _snapshot_files(runtime, snapshot_id: str) -> dict[str, bytes]:
    if not hasattr(runtime, "view"):
        return {}
    try:
        return dict(runtime.view(snapshot_id).files)
    except Exception:
        return {}


def _compute_unified_diff(runtime, base_id: str, target_id: str) -> str:
    base_files = _snapshot_files(runtime, base_id)
    target_files = _snapshot_files(runtime, target_id)
    diffs: list[str] = []
    for path in sorted(set(base_files) | set(target_files)):
        raw_before = base_files.get(path, b"")
        raw_after = target_files.get(path, b"")
        if hasattr(raw_before, "content"):
            raw_before = raw_before.content
        if hasattr(raw_after, "content"):
            raw_after = raw_after.content
        if raw_before == raw_after:
            continue
        try:
            old_lines = raw_before.decode("utf-8").splitlines(keepends=True)
            new_lines = raw_after.decode("utf-8").splitlines(keepends=True)
        except (UnicodeDecodeError, AttributeError):
            continue
        from_name = "/dev/null" if path not in base_files else f"a/{path}"
        to_name = "/dev/null" if path not in target_files else f"b/{path}"
        patch = "".join(difflib.unified_diff(old_lines, new_lines, fromfile=from_name, tofile=to_name))
        if patch:
            diffs.append(f"diff --git a/{path} b/{path}\n{patch}")
    return "\n".join(diffs)


def _evaluate_avg_k(
    runtime,
    *,
    key_prefix: str,
    snapshot_id: str,
    task_ids: list[str] | tuple[str, ...],
    k_samples: int,
    metric: str,
    pass_threshold: float,
    attempt: str | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Run k managed Train evaluations (avg@k) and aggregate per-task solve rates."""
    reports: list[dict[str, Any]] = []
    eval_ids: list[str] = []
    per_task_scores: dict[str, list[float]] = {}
    all_trials: list[dict[str, Any]] = []
    eval_tasks = tuple(task_ids)

    for sample_idx in range(max(1, k_samples)):
        eval_id = key_prefix if sample_idx == 0 else f"{key_prefix}:s{sample_idx}"
        report = runtime.evaluate(
            eval_id,
            snapshot_id,
            "train",
            attempt=attempt,
            task_ids=eval_tasks,
        )
        if not report.get("complete"):
            return {"complete": False, "eval_ids": eval_ids, "reports": reports}, all_trials
        reports.append(report)
        eval_ids.append(eval_id)
        trials = extract_trial_records_from_report(report, metric)
        all_trials.extend(trials)
        for trial in trials:
            tid = str(trial.get("task_id") or "")
            if tid:
                per_task_scores.setdefault(tid, []).append(float(trial.get("score", 0.0)))

    task_rates: dict[str, float] = {}
    solved_tasks: list[str] = []
    partial_tasks: list[str] = []
    failed_tasks: list[str] = []
    for tid in eval_tasks:
        samples = per_task_scores.get(tid) or []
        rate = sum(samples) / len(samples) if samples else 0.0
        task_rates[tid] = round(rate, 6)
        if rate >= pass_threshold:
            solved_tasks.append(tid)
        else:
            failed_tasks.append(tid)
            if rate > 0.0:
                partial_tasks.append(tid)

    avg_score = sum(task_rates.values()) / len(eval_tasks) if eval_tasks else 0.0
    summary = {
        "complete": True,
        "eval_ids": eval_ids,
        "primary_eval_id": eval_ids[0] if eval_ids else None,
        "reports": reports,
        "score": round(avg_score, 6),
        "task_rates": task_rates,
        "solved_tasks": solved_tasks,
        "partial_tasks": partial_tasks,
        "failed_tasks": failed_tasks,
    }
    return summary, all_trials


def _format_train_evidence(
    trials_by_task: dict[str, list[dict[str, Any]]],
    focus_tasks: list[str],
    *,
    max_traces: int,
    max_trace_chars: int,
) -> str:
    rows: list[tuple[float, str, str]] = []
    for tid in focus_tasks:
        records = trials_by_task.get(tid) or []
        if not records:
            rows.append((0.0, tid, f"- task={tid} (no recorded trial)"))
            continue
        worst = min(records, key=lambda rec: float(rec.get("score", 0.0)))
        score = float(worst.get("score", 0.0))
        lines = [f"- task={tid} score={score:.4f}"]
        err = str(worst.get("error") or "").strip()
        if err:
            lines.append(f"  error: {err[:300]}")
        out = str(worst.get("output") or "").strip()
        if out:
            half = max_trace_chars // 2
            lines.append(f"  output: {out[:half]}")
        trace = str(worst.get("trace") or "").strip()
        if trace:
            half = max_trace_chars // 2
            lines.append(f"  public_feedback: {trace[:half]}")
        rows.append((score, tid, "\n".join(lines)))
    rows.sort(key=lambda item: (item[0], item[1]))
    return "\n".join(row[2] for row in rows[:max_traces]) if rows else "(no Train evidence)"


def _parse_json_plan(report: DiagnosisReport | None) -> dict[str, Any]:
    if report is None or not report.plan:
        return {}
    try:
        parsed = json.loads(report.plan)
        return parsed if isinstance(parsed, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def _collect_verifier_outputs(
    trials_by_task: dict[str, list[dict[str, Any]]],
    claimed_tasks: list[str] | tuple[str, ...],
) -> list[str]:
    outputs: list[str] = []
    for tid in claimed_tasks:
        for rec in (trials_by_task.get(tid) or ())[-4:]:
            trace = str(rec.get("trace") or "").strip()
            if trace:
                outputs.append(trace)
            out = str(rec.get("output") or "").strip()
            if out:
                outputs.append(out)
    return outputs


def _effective_bounded_regression(
    deltas_info: dict[str, Any],
    *,
    guard_strict: bool,
    margin: float,
) -> float:
    """Compute effective bounded regression, ignoring micro-drops <= margin when guard_strict=False."""
    if guard_strict or margin <= 0.0:
        return float(deltas_info["bounded_regression"])
    total = 0.0
    for row in deltas_info.get("task_deltas") or ():
        drop = -float(row.get("delta", 0.0))
        if drop > margin + 1e-9:
            total += drop
    return round(total, 6)


def _risk_class_downgrade(
    decision: str,
    *,
    surface: str,
    routed_code: bool,
    regressed_tasks: list[str],
) -> tuple[str, str | None]:
    """Downgrade unrouted code/mixed PROMOTE verdicts that exhibit any task regression to ARCHIVE."""
    high_risk_surface = surface in ("code", "mixed") and not routed_code
    if decision == "PROMOTE" and high_risk_surface and regressed_tasks:
        return (
            "ARCHIVE",
            f"Risk-class downgrade: unrouted {surface} edit regressed {regressed_tasks[:4]}",
        )
    return decision, None


def _can_qd_archive(
    *,
    config: dict[str, Any],
    variant_kind: str,
    deltas_info: dict[str, Any],
    parent_rates: dict[str, float],
    candidate_rates: dict[str, float],
    claimed_tasks: list[str] | tuple[str, ...],
    before_complexity: HarnessComplexity | None = None,
    after_complexity: HarnessComplexity | None = None,
    diff_text: str = "",
) -> bool:
    """Enforce qd_archive, qd_solved_threshold, archive_all, and archive_max_regressions."""
    max_regs = int(config["archive_max_regressions"])
    if len(deltas_info.get("regressed_tasks") or ()) > max_regs:
        return False
    if config["archive_all"]:
        return True
    if not config["qd_archive"]:
        return False
    if variant_kind == "PRUNE":
        added_lines, removed_lines = diff_line_counts(diff_text)
        return removed_lines > added_lines and removed_lines > 0
    if variant_kind == "CONSOLIDATE":
        if before_complexity is not None and after_complexity is not None:
            return is_complexity_reduced(before_complexity, after_complexity)
        return False
    qd_thresh = float(config["qd_solved_threshold"])
    pass_thresh = float(config["pass_threshold"])
    probe_tasks = list(claimed_tasks) if claimed_tasks else list(candidate_rates.keys())
    for task_id in probe_tasks:
        after_rate = float(candidate_rates.get(task_id, 0.0))
        before_rate = float(parent_rates.get(task_id, 0.0))
        if after_rate > qd_thresh and before_rate < pass_thresh and after_rate > before_rate + 1e-9:
            return True
    return False


def _confirm_plan(
    config: dict[str, Any],
    *,
    eval_panel: tuple[str, ...],
    mini_task_rates: dict[str, float],
) -> tuple[bool, int]:
    """Determine whether confirmation evaluation runs and with what avg@k repeats."""
    panel_covered = not (set(eval_panel) - set(mini_task_rates))
    if config["confirm_before_parent"]:
        return True, int(config["confirm_k_samples"])
    if panel_covered:
        return False, 0
    if config["defer_node_full_eval"]:
        # Fixed eval panel scored at k=1 (no avg@confirm_k repeats when confirm_before_parent=False).
        return True, 1
    return True, 1


def _scalar_verdict(
    *,
    variant_kind: str,
    deltas_info: dict[str, Any],
    guard_tasks: list[str],
    claimed_tasks: list[str],
    parent_rates: dict[str, float],
    candidate_rates: dict[str, float],
    before_complexity: HarnessComplexity,
    after_complexity: HarnessComplexity,
    diff_text: str,
    config: dict[str, Any],
) -> dict[str, Any]:
    """Deterministic preserve-and-extend / prune / consolidate verdict fallback."""
    net_gain = float(deltas_info["net_gain"])
    bounded_reg = float(deltas_info["bounded_regression"])
    tol = float(config["regression_tolerance"])
    margin = float(config["regression_margin"])
    eff_reg = _effective_bounded_regression(
        deltas_info,
        guard_strict=bool(config["guard_strict"]),
        margin=margin,
    )

    guard_regressed = []
    for gtask in guard_tasks:
        before = float(parent_rates.get(gtask, 0.0))
        after = float(candidate_rates.get(gtask, 0.0))
        drop = before - after
        if config["guard_strict"] and drop > 1e-9:
            guard_regressed.append(gtask)
        elif not config["guard_strict"] and drop > max(tol, margin) + 1e-9:
            guard_regressed.append(gtask)

    if variant_kind == "PRUNE":
        added_lines, removed_lines = diff_line_counts(diff_text)
        net_removed = removed_lines > added_lines and removed_lines > 0
        if not guard_regressed and eff_reg <= tol + 1e-9 and net_removed:
            return {
                "decision": "PROMOTE",
                "confidence": 0.85,
                "rationale": f"PRUNE preserved tasks with net deletion (-{removed_lines}/+{added_lines}).",
                "lesson": "Removing redundant harness additions preserved capability while reducing complexity.",
                "next_directive": "Continue pruning or extending remaining failing tasks.",
            }
        if net_removed and guard_regressed:
            return {
                "decision": "ARCHIVE",
                "confidence": 0.6,
                "rationale": (
                    f"PRUNE removed code (-{removed_lines}/+{added_lines}) "
                    f"but regressed guards {guard_regressed}."
                ),
                "lesson": "Removed segment appears load-bearing on guard tasks.",
                "next_directive": "Keep load-bearing code intact and target unused rules instead.",
            }
        return {
            "decision": "REJECT",
            "confidence": 0.8,
            "rationale": "PRUNE did not achieve clean deletion-dominated simplification.",
            "lesson": "Prune edits must be deletion-dominated without regressions.",
            "next_directive": "Target a clearly redundant addition for removal.",
        }

    if variant_kind == "CONSOLIDATE":
        simpler = is_complexity_reduced(before_complexity, after_complexity)
        if not guard_regressed and eff_reg <= tol + 1e-9 and simpler:
            return {
                "decision": "PROMOTE",
                "confidence": 0.85,
                "rationale": (
                    f"CONSOLIDATE preserved capability and lowered complexity "
                    f"({before_complexity.total_loc}->{after_complexity.total_loc} loc, "
                    f"{before_complexity.branches}->{after_complexity.branches} branches)."
                ),
                "lesson": "Consolidating overlapping rules simplified the harness without regressions.",
                "next_directive": "Build further additive extensions atop the simplified harness.",
            }
        if simpler and guard_regressed:
            return {
                "decision": "ARCHIVE",
                "confidence": 0.6,
                "rationale": f"CONSOLIDATE lowered complexity but regressed guards {guard_regressed}.",
                "lesson": "Consolidated mechanism dropped a subtle edge case needed by guard tasks.",
                "next_directive": "Preserve edge-case handling during consolidation.",
            }
        return {
            "decision": "REJECT",
            "confidence": 0.8,
            "rationale": "CONSOLIDATE did not measurably reduce complexity while preserving capability.",
            "lesson": "Consolidations must reduce lines or branches without regressing tasks.",
            "next_directive": "Fold overlapping special cases into one shorter general path.",
        }

    # ADDITIVE branch: preserve-and-extend contract g(c) > 0 and R_eff(c) <= delta.
    extends = net_gain > 1e-9 if config["require_extension"] else net_gain >= -1e-9
    preserves = (not guard_regressed) and (eff_reg <= tol + 1e-9)

    if extends and preserves:
        return {
            "decision": "PROMOTE",
            "confidence": 0.8,
            "rationale": f"Preserve-and-extend satisfied (g={net_gain:+.3f}, R={eff_reg:.3f} <= {tol:.3f}).",
            "lesson": f"Additive edit improved claimed tasks ({deltas_info['improved_tasks']}) without regressions.",
            "next_directive": "Confirm on preservation probe and build on this lineage.",
        }
    if _can_qd_archive(
        config=config,
        variant_kind=variant_kind,
        deltas_info=deltas_info,
        parent_rates=parent_rates,
        candidate_rates=candidate_rates,
        claimed_tasks=claimed_tasks,
    ):
        reg_list = deltas_info["regressed_tasks"]
        return {
            "decision": "ARCHIVE",
            "confidence": 0.65,
            "rationale": (
                f"QD specialist archived (g={net_gain:+.3f}, "
                f"R={bounded_reg:.3f}, guards={guard_regressed}) for recombination."
            ),
            "lesson": f"Specialist showed targeted progress with collateral regression on {reg_list}.",
            "next_directive": "Recombine this specialist with a complementary parent preserving guards.",
        }
    return {
        "decision": "REJECT",
        "confidence": 0.75,
        "rationale": f"Failed preserve-and-extend (g={net_gain:+.3f}, R={bounded_reg:.3f}, guards={guard_regressed}).",
        "lesson": f"Edit regressed {deltas_info['regressed_tasks']} or failed to improve {claimed_tasks}.",
        "next_directive": "Propose a narrower additive change addressing the diagnosed root cause.",
    }


def _collect_snapshots(archive: DarwinXArchive, root: str) -> list[str]:
    snaps = [root]
    for node in archive.nodes.values():
        if node.status in ("completed", "archived") and node.snapshot_id not in snaps:
            snaps.append(node.snapshot_id)
    return snaps


def _finish_no_edit(runtime, attempt_id: str, parent: DarwinXNode, root_id: str | None, reason: str) -> None:
    if parent.node_id == root_id:
        runtime.finish_attempt(attempt_id, "no_change", reason, parent=parent.snapshot_id)
    else:
        runtime.fail(attempt_id, reason)


def _format_deltas_text(deltas: list[dict[str, Any]]) -> str:
    if not deltas:
        return "- (none)"
    return "\n".join(
        f"- `{row['task']}`: {row['before_rate']:.3f} -> {row['after_rate']:.3f} (delta={row['delta']:+.3f})"
        for row in deltas
    )


class DarwinXOrchestrator:
    """Population-based harness selection orchestrator implementing DarwinX on CO-RSI."""

    @staticmethod
    def run(ctx):
        runtime = ctx.runtime
        config = normalize_config(dict(ctx.config))
        root = ctx.root
        metric = runtime.config["primary_metric"]
        if metric is None:
            raise ValueError("DarwinX requires a declared primary metric")

        train_tasks = tuple(task.task_id for task in runtime.tasks if task.split == "train")
        val_tasks = tuple(task.task_id for task in runtime.tasks if task.split == "val")
        if not train_tasks or not val_tasks:
            raise ValueError("DarwinX requires non-empty train and val splits")

        eval_panel = (
            build_fixed_panel(train_tasks, int(config["eval_panel_size"]), runtime_seed(runtime, config))
            if config["fixed_eval_panel"]
            else train_tasks
        )

        # ── Step 0: INIT (Root Train evaluation + Baseline Validation) ──────
        root_train_summary, root_trials = _evaluate_avg_k(
            runtime,
            key_prefix="darwinx:root:train",
            snapshot_id=root,
            task_ids=eval_panel,
            k_samples=int(config["confirm_k_samples"]),
            metric=metric,
            pass_threshold=float(config["pass_threshold"]),
        )
        if not root_train_summary["complete"]:
            return runtime.finish_selected(runtime.stop_reason() or "baseline_failed", [], None)

        baseline_val = runtime.evaluate("baseline", root, "val")
        if not baseline_val["complete"]:
            return runtime.finish_selected(runtime.stop_reason() or "baseline_failed", [], None)

        direction = baseline_val["conditions"]["metrics"][metric]["direction"]
        if direction != "maximize":
            raise ValueError(
                f"DarwinX requires a maximize primary metric (got {metric!r} with direction={direction!r})"
            )
        if runtime.max_attempts == 0:
            return runtime.finish_selected("evaluation_only", [root], root, selected_evaluation="baseline")

        trials_by_task: dict[str, list[dict[str, Any]]] = {}
        for rec in root_trials:
            tid = str(rec.get("task_id") or "")
            if tid:
                trials_by_task.setdefault(tid, []).append(rec)

        start_round, imported = runtime.import_round("darwinx")
        if imported:
            state = dict(imported)
            archive = DarwinXArchive.from_dict(state["archive"])
            loaded_eval_ids = set(root_train_summary["eval_ids"]) | {"baseline"}
            for eid in archive.eval_ids:
                if eid in loaded_eval_ids or ":val:" in eid:
                    continue
                rep = None
                with contextlib.suppress(Exception):
                    rep = runtime.evaluation_report(eid)
                if not isinstance(rep, dict) or not rep.get("complete"):
                    continue
                if rep.get("purpose") == "val" or rep.get("split") == "val":
                    continue
                for rec in extract_trial_records_from_report(rep, metric):
                    tid = str(rec.get("task_id") or "")
                    if tid:
                        trials_by_task.setdefault(tid, []).append(rec)
        else:
            theme_tally, theme_digest = (
                summarize_failure_themes(root_trials, pass_threshold=float(config["pass_threshold"]))
                if config["failure_theme"]
                else ({}, "")
            )
            root_complexity = measure_complexity(_snapshot_files(runtime, root)).to_dict()
            root_node = DarwinXNode(
                node_id="root",
                snapshot_id=root,
                parent_id=None,
                attempt_id=None,
                status="completed",
                node_class="root",
                variant_kind="ROOT",
                score=float(root_train_summary["score"]),
                net_gain=0.0,
                cumulative_gain=0.0,
                bounded_regression=0.0,
                surface="none",
                solved_tasks=list(root_train_summary["solved_tasks"]),
                partial_tasks=list(root_train_summary["partial_tasks"]),
                failed_tasks=list(root_train_summary["failed_tasks"]),
                task_rates=dict(root_train_summary["task_rates"]),
                eval_ids=list(root_train_summary["eval_ids"]),
                primary_eval_id=root_train_summary["primary_eval_id"],
                complexity=root_complexity,
                created_step=0,
            )
            archive = DarwinXArchive(
                root_id="root",
                failure_theme_digest=theme_digest,
                failure_theme_tally=theme_tally,
                eval_ids=["baseline"],
            )
            archive.add_node(root_node)
            state = {
                "archive": archive.to_dict(),
                "steps_completed": 0,
                "merges_completed": 0,
                "merge_windows_checked": 0,
                "attempts_used": 0,
                "eval_ids": list(archive.eval_ids),
            }

        total_steps = int(config["total_steps"])
        merge_every = int(config["merge_every"])
        max_rounds = max(total_steps * 2 + 2, runtime.max_attempts + 2, 1)
        reason = "total_steps"

        for round_zero in runtime.rounds("darwinx", start_round, limit=max_rounds):
            round_idx = round_zero + 1
            stop = runtime.stop_reason()
            if stop:
                reason = stop
                break

            steps_done = int(state["steps_completed"])
            if steps_done >= total_steps:
                reason = "total_steps"
                break

            remaining_attempts = runtime.max_attempts - int(state["attempts_used"])
            if remaining_attempts <= 0:
                reason = "attempt_limit"
                break

            remaining_steps = total_steps - steps_done
            wave_size = min(int(config["max_workers"]), remaining_steps, remaining_attempts)

            try:
                # 1. Execute one wave of 1..wave_size evolution branches
                if wave_size == 1:
                    step_num = steps_done + 1
                    produced = DarwinXOrchestrator._run_evolution_branch(
                        runtime=runtime,
                        config=config,
                        archive=archive,
                        step_num=step_num,
                        slot=0,
                        eval_panel=eval_panel,
                        metric=metric,
                        trials_by_task=trials_by_task,
                        active_claims=set(),
                        attempt_budget=remaining_attempts,
                    )
                    state["steps_completed"] = step_num
                    state["attempts_used"] = int(state["attempts_used"]) + int(produced["attempts_used"])
                else:
                    # Parallel wave: plan parents & disjoint claims upfront, then execute stages concurrently
                    wave_outcome = DarwinXOrchestrator._run_parallel_wave(
                        runtime=runtime,
                        config=config,
                        archive=archive,
                        start_step=steps_done + 1,
                        wave_size=wave_size,
                        eval_panel=eval_panel,
                        metric=metric,
                        trials_by_task=trials_by_task,
                        attempt_budget=remaining_attempts,
                    )
                    state["steps_completed"] = steps_done + wave_size
                    state["attempts_used"] = int(state["attempts_used"]) + int(wave_outcome["attempts_used"])

                # 2. Periodic recombination (merge complementary specialists)
                new_steps_done = int(state["steps_completed"])
                merges_due = (new_steps_done // merge_every) if merge_every > 0 else 0
                windows_checked = int(state.get("merge_windows_checked", state["merges_completed"]))
                merge_scheduled = (
                    merge_every > 0 and new_steps_done < total_steps and merges_due > windows_checked
                )
                has_merge_budget = int(state["attempts_used"]) < runtime.max_attempts and not runtime.stop_reason()
                if merge_scheduled and has_merge_budget:
                    merge_ran = DarwinXOrchestrator._run_recombination_step(
                        runtime=runtime,
                        config=config,
                        archive=archive,
                        merge_idx=int(state["merges_completed"]) + 1,
                        step_num=new_steps_done,
                        eval_panel=eval_panel,
                        metric=metric,
                        trials_by_task=trials_by_task,
                    )
                    state["merge_windows_checked"] = merges_due
                    if merge_ran:
                        state["merges_completed"] = int(state["merges_completed"]) + 1
                        state["attempts_used"] = int(state["attempts_used"]) + 1

                state["archive"] = archive.to_dict()
                state["eval_ids"] = list(archive.eval_ids)
                runtime.commit_round("darwinx", round_zero, state, _collect_snapshots(archive, root))
                best_conf = archive.best_confirmed_node()
                runtime.record(
                    f"darwinx:round:{round_idx}:summary",
                    {
                        "steps_completed": state["steps_completed"],
                        "total_nodes": len(archive.nodes),
                        "confirmed_nodes": len(archive.steering_nodes()),
                        "best_confirmed_id": best_conf.node_id if best_conf else "root",
                    },
                )
            except BudgetExhausted:
                state["archive"] = archive.to_dict()
                state["eval_ids"] = list(archive.eval_ids)
                reason = runtime.stop_reason() or "budget_exhausted"
                break

        if reason == "total_steps" and runtime.stop_reason() == "deadline":
            reason = "deadline"

        # ── Step 3: FINAL HELD-OUT VALIDATION SELECTION (S-05 compliant) ────
        best_snapshot = root
        best_val_eval = "baseline"
        best_val_score = _primary_score(baseline_val, metric)
        top_confirmed = archive.top_confirmed_nodes(int(config["max_val_candidates"]))

        for idx, node in enumerate(top_confirmed):
            if node.snapshot_id == root:
                continue
            if runtime.stop_reason():
                break
            val_eval_id = f"darwinx:final:val:{idx}:{node.node_id}"
            try:
                val_report = runtime.evaluate(val_eval_id, node.snapshot_id, "val", attempt=node.attempt_id)
            except BudgetExhausted:
                break
            if not val_report.get("complete"):
                continue
            archive.add_eval_id(val_eval_id)
            score = _primary_score(val_report, metric)
            if _is_better_score(score, best_val_score, direction):
                best_val_score = score
                best_snapshot = node.snapshot_id
                best_val_eval = val_eval_id

        runtime.promote(best_snapshot, key="darwinx:promotion")
        versions = _collect_snapshots(archive, root)
        return runtime.finish_selected(
            reason,
            versions,
            best_snapshot,
            selected_evaluation=best_val_eval,
            darwinx_steps_completed=int(state["steps_completed"]),
            darwinx_total_nodes=len(archive.nodes),
            darwinx_confirmed_nodes=len(archive.steering_nodes()),
            darwinx_archived_nodes=sum(1 for n in archive.nodes.values() if n.status == "archived"),
            darwinx_merges_completed=int(state["merges_completed"]),
        )

    @staticmethod
    def _select_parent(
        runtime,
        config: dict[str, Any],
        archive: DarwinXArchive,
        *,
        step_num: int,
        step_key: str,
    ) -> tuple[DarwinXNode, str]:
        fallback_node, fallback_mode = archive.select_parent_mixed(
            step_key=step_key,
            broaden_prob=float(config["broaden_prob"]),
            parent_deepest_p=float(config["parent_deepest_p"]),
        )
        if config["parent_strategy"] != "llm_first" or len(archive.eligible_population()) <= 1:
            return fallback_node, fallback_mode

        ctrl_attempt = f"attempt-{step_num}-select"
        root_node = archive.nodes.get(archive.root_id) if archive.root_id else None
        ctrl_parent = root_node.snapshot_id if root_node is not None else fallback_node.snapshot_id
        _start_control(runtime, ctrl_attempt, parent=ctrl_parent)
        cards = archive.archive_cards()
        collective = (
            archive.render_collective_knowledge(
                max_entries=int(config["ltm_max_entries"]),
                include_themes=bool(config["failure_theme"]),
            )
            if config["collective_knowledge"]
            else ""
        )
        select_request = {
            "mode": "llm_first",
            "step_idx": step_num,
            "archive_cards": tuple(cards),
            "collective_knowledge_block": collective,
            "proposer_max_attempts": int(config["proposer_max_attempts"]),
        }
        chosen = fallback_node
        mode = f"llm_first_fallback_{fallback_mode}"
        try:
            selection = runtime.compute(
                f"{ctrl_attempt}:parent_select",
                runtime.operator_spec("select"),
                request=select_request,
                target_snapshot_id=ctrl_parent,
                slot="select",
                role="select",
            )
            picked_id = str(getattr(selection, "parent_id", "") or "").strip()
            eligible_map = {n.node_id: n for n in archive.eligible_population()}
            if picked_id in eligible_map:
                chosen = eligible_map[picked_id]
                mode = "llm_first"
        except BudgetExhausted:
            runtime.fail(ctrl_attempt, "Budget exhausted during parent selection")
            raise
        except FAILURES:
            pass
        runtime.finish_attempt(
            ctrl_attempt,
            "no_change",
            f"DarwinX parent selection chose {chosen.node_id} ({mode})",
            parent=ctrl_parent,
        )
        return chosen, mode

    @staticmethod
    def _run_evolution_branch(
        *,
        runtime,
        config: dict[str, Any],
        archive: DarwinXArchive,
        step_num: int,
        slot: int,
        eval_panel: tuple[str, ...],
        metric: str,
        trials_by_task: dict[str, list[dict[str, Any]]],
        active_claims: set[str],
        attempt_budget: int,
    ) -> dict[str, Any]:
        step_key = f"seed={runtime_seed(runtime, config)}:step={step_num}:slot={slot}"
        parent, _sel_mode = DarwinXOrchestrator._select_parent(
            runtime,
            config,
            archive,
            step_num=step_num,
            step_key=step_key,
        )
        variant_kind = archive.draw_variant_kind(parent.node_id, step_key, config)
        claimed_tasks, target_cluster = archive.claim_tasks(
            parent=parent,
            all_train_tasks=eval_panel,
            n_tasks=int(config["n_failure_tasks"]),
            step_key=step_key,
            active_claims=active_claims,
            cluster_claim=bool(config["cluster_claim"]),
            custom_clusters=config["clusters"] or None,
        )
        active_claims.update(claimed_tasks)
        if variant_kind == "ADDITIVE" and not claimed_tasks:
            return {"attempts_used": 0}

        parent_ref_eval = parent.primary_eval_id or "darwinx:root:train"
        parent_report = runtime.evaluation_report(parent_ref_eval)
        parent_complexity = (
            HarnessComplexity.from_dict(parent.complexity)
            if parent.complexity
            else measure_complexity(_snapshot_files(runtime, parent.snapshot_id))
        )
        root_node_obj = archive.nodes.get(archive.root_id) if archive.root_id else None
        root_snap = root_node_obj.snapshot_id if root_node_obj is not None else parent.snapshot_id
        lineage_diff_block = ""
        if variant_kind in ("PRUNE", "CONSOLIDATE") and parent.snapshot_id != root_snap:
            cum_diff = _compute_unified_diff(runtime, root_snap, parent.snapshot_id)
            if cum_diff:
                lineage_diff_block = (
                    f"## Accumulated Diff Since Root (`root -> {parent.node_id}`)\n```diff\n{cum_diff}\n```"
                )

        prior_feedback_lines: list[str] = []
        attempts_used = 0
        max_iters = int(config["max_loop_iters"])

        for inner_idx in range(1, max_iters + 1):
            if runtime.stop_reason() or attempts_used >= attempt_budget:
                break

            canary_key = step_key if inner_idx == 1 else f"{step_key}:iter={inner_idx}"
            guard_tasks = (
                archive.pick_guard_canaries(
                    passing_tasks=parent.solved_tasks,
                    claimed_tasks=claimed_tasks,
                    guard_count=int(config["guard_count"]),
                    step_key=canary_key,
                    custom_clusters=config["clusters"] or None,
                )
                if config["guard_enabled"]
                else []
            )
            mini_eval_tasks = list(dict.fromkeys([*claimed_tasks, *guard_tasks]))
            if not mini_eval_tasks:
                mini_eval_tasks = list(eval_panel[: max(1, int(config["n_failure_tasks"]))])

            sub_attempt = f"attempt-{step_num}" if inner_idx == 1 else f"attempt-{step_num}-i{inner_idx}"
            runtime.start(sub_attempt, parent=parent.snapshot_id)
            attempts_used += 1

            try:
                collective_block = (
                    archive.render_collective_knowledge(
                        max_entries=int(config["ltm_max_entries"]),
                        include_themes=bool(config["failure_theme"]),
                    )
                    if config["collective_knowledge"]
                    else ""
                )
                self_contrast_block = (
                    build_self_contrast_block(
                        claimed_tasks,
                        trials_by_task,
                        pass_threshold=float(config["pass_threshold"]),
                    )
                    if config["self_contrast"]
                    else ""
                )
                preserve_block = ""
                if config["preserve_extend"] and variant_kind == "ADDITIVE":
                    if config["specialist_contract"]:
                        core, _peri, peri_ev = tier_tasks(
                            parent.solved_tasks,
                            archive.task_stats,
                            fragility_cutoff=float(config["fragility_cutoff"]),
                        )
                        preserve_block = build_specialist_contract(core, peri_ev, claimed_tasks, kind="mutation")
                    else:
                        preserve_block = build_preserve_extend_contract(
                            parent.solved_tasks,
                            claimed_tasks,
                            kind="mutation",
                        )
                routed_block = (
                    build_routed_code_contract(target_cluster)
                    if config["routed_code"] and variant_kind == "ADDITIVE"
                    else ""
                )
                prior_block = (
                    "## Feedback From Earlier Inner Iterations\n" + "\n".join(prior_feedback_lines[-4:])
                    if prior_feedback_lines
                    else ""
                )
                lineage_summary = " -> ".join(
                    f"{n.node_id}[{n.variant_kind}:{n.score:.3f}]" for n in archive.lineage_nodes(parent.node_id)
                )
                train_evidence = _format_train_evidence(
                    trials_by_task,
                    mini_eval_tasks,
                    max_traces=int(config["max_traces_per_candidate"]),
                    max_trace_chars=int(config["max_trace_chars"]),
                )
                analyze_request = DiagnoseInput(
                    parent=runtime.state.view(parent.snapshot_id),
                    rollout=parent_report,
                    stage_notes={
                        "variant_kind": variant_kind,
                        "objective": str(runtime.config.get("objective") or "Improve reusable harness capability."),
                        "step_idx": step_num,
                        "inner_iter": inner_idx,
                        "max_loop_iters": max_iters,
                        "parent_node_id": parent.node_id,
                        "parent_score": round(parent.score, 4),
                        "parent_cum_gain": round(parent.cumulative_gain, 4),
                        "parent_depth": archive.lineage_depth(parent.node_id),
                        "claimed_tasks": tuple(claimed_tasks),
                        "guard_tasks": tuple(guard_tasks),
                        "solved_tasks": tuple(parent.solved_tasks[:24]),
                        "target_cluster": target_cluster or "general",
                        "complexity_summary": json.dumps(parent_complexity.to_dict()),
                        "lineage_summary": lineage_summary,
                        "lineage_diff_block": lineage_diff_block,
                        "preserve_extend_block": preserve_block,
                        "routed_code_block": routed_block,
                        "collective_knowledge_block": collective_block,
                        "self_contrast_block": self_contrast_block,
                        "prior_feedback_block": prior_block,
                        "train_evidence": train_evidence,
                        "max_evidence_chars": int(config["max_evidence_chars"]),
                        "proposer_max_attempts": int(config["proposer_max_attempts"]),
                    },
                )
                try:
                    diagnosis = runtime.compute(
                        f"{sub_attempt}:analyze",
                        runtime.operator_spec("diagnose"),
                        request=analyze_request,
                        target_snapshot_id=parent.snapshot_id,
                        slot="diagnose",
                        role="diagnose",
                    )
                except FAILURES as exc:
                    runtime.fail(sub_attempt, f"DarwinX analyze failed: {exc}")
                    prior_feedback_lines.append(f"- iter {inner_idx} analyze failed: {exc}")
                    continue

                try:
                    cand_snap, receipt = runtime.edit(
                        f"{sub_attempt}:optimize",
                        parent.snapshot_id,
                        runtime.operator_spec("optimize"),
                        request=diagnosis,
                        origin_parent_id=parent.snapshot_id,
                        slot="optimize",
                    )
                    mutation, diff_obj = _mutation_from_edit(runtime, parent.snapshot_id, cand_snap, receipt)
                except FAILURES as exc:
                    runtime.fail(sub_attempt, f"DarwinX optimize failed: {exc}")
                    prior_feedback_lines.append(f"- iter {inner_idx} optimize failed: {exc}")
                    continue

                candidate_id = mutation.get("snapshot_id")
                if candidate_id is None or candidate_id == parent.snapshot_id:
                    _finish_no_edit(
                        runtime,
                        sub_attempt,
                        parent,
                        archive.root_id,
                        f"DarwinX step {step_num} iter {inner_idx} produced no file changes",
                    )
                    prior_feedback_lines.append(f"- iter {inner_idx}: optimizer produced no file changes.")
                    continue

                runtime.record_candidate(
                    sub_attempt,
                    parent.snapshot_id,
                    mutation,
                    parent_report,
                    reference_evaluations=[parent_ref_eval],
                )
                # Framework filter (Scope / resource guard)
                try:
                    flt_decision = runtime.compute(
                        f"{sub_attempt}:filter",
                        runtime.operator_spec("filter"),
                        request=FilterInput(
                            parent=runtime.state.view(parent.snapshot_id),
                            candidate=runtime.state.view(candidate_id),
                            diff=diff_obj,
                            rollout=parent_report,
                        ),
                        target_snapshot_id=candidate_id,
                        slot="filter",
                        role="filter",
                    )
                except FAILURES as exc:
                    runtime.fail(sub_attempt, f"DarwinX filter error: {exc}")
                    prior_feedback_lines.append(f"- iter {inner_idx}: filter error: {exc}")
                    continue

                if not flt_decision.accepted:
                    runtime.finish_attempt(
                        sub_attempt,
                        "rejected_filter",
                        f"Rejected by resource filter: {flt_decision.reason}",
                        parent=parent.snapshot_id,
                        candidate=candidate_id,
                    )
                    prior_feedback_lines.append(
                        f"- iter {inner_idx}: rejected by resource filter ({flt_decision.reason})."
                    )
                    continue

                # DarwinX static guards (anti-cheat, overfit, additive locality)
                diff_text = _compute_unified_diff(runtime, parent.snapshot_id, candidate_id)
                surface = classify_diff_surface(
                    diff_text,
                    skill_markers=config["skill_path_markers"],
                    shared_core_paths=config["shared_core_paths"],
                )
                if config["anti_cheat"]:
                    cheat_hits = scan_anti_cheat(diff_text)
                    if cheat_hits:
                        reason_text = "; ".join(v.pattern for v in cheat_hits[:3])
                        poison_id = archive.allocate_node_id("node")
                        archive.record_lesson(
                            node_id=poison_id,
                            kind="poisoned",
                            surface=surface,
                            variant_kind=variant_kind,
                            rationale=reason_text,
                            lesson=f"Anti-cheat rejected tampering attempt: {reason_text}",
                            next_directive="Never weaken verification checks or hardcode task answers.",
                            improved=[],
                            regressed=[],
                            max_entries=int(config["ltm_max_entries"]),
                        )
                        archive.add_node(
                            DarwinXNode(
                                node_id=poison_id,
                                snapshot_id=candidate_id,
                                parent_id=parent.node_id,
                                attempt_id=sub_attempt,
                                status="poisoned",
                                node_class="poisoned",
                                variant_kind=variant_kind,
                                score=0.0,
                                net_gain=0.0,
                                cumulative_gain=parent.cumulative_gain,
                                bounded_regression=0.0,
                                surface=surface,
                                rationale=reason_text,
                                created_step=step_num,
                            )
                        )
                        runtime.finish_attempt(
                            sub_attempt,
                            "rejected_filter",
                            f"Poisoned by anti-cheat: {reason_text}",
                            parent=parent.snapshot_id,
                            candidate=candidate_id,
                        )
                        prior_feedback_lines.append(f"- iter {inner_idx}: POISONED by anti-cheat ({reason_text}).")
                        continue

                if config["overfit_guard"]:
                    overfit_hits = scan_overfitting(
                        diff_text,
                        claimed_tasks=claimed_tasks,
                        verifier_outputs=_collect_verifier_outputs(trials_by_task, claimed_tasks),
                    )
                    if overfit_hits:
                        reason_text = "; ".join(f"{v.kind}:{v.pattern}" for v in overfit_hits[:3])
                        runtime.finish_attempt(
                            sub_attempt,
                            "rejected_filter",
                            f"Overfitting guard rejected diff: {reason_text}",
                            parent=parent.snapshot_id,
                            candidate=candidate_id,
                        )
                        prior_feedback_lines.append(
                            f"- iter {inner_idx}: overfitting guard rejected diff ({reason_text}); generalize."
                        )
                        continue

                if config["additive_scope"] and variant_kind == "ADDITIVE":
                    loc_hits = scan_locality(
                        diff_text,
                        max_deletions=int(config["max_deletions"]),
                        shared_core_churn_budget=int(config["shared_core_churn_budget"]),
                        new_core_file_churn_budget=int(config["new_core_file_churn_budget"]),
                        skill_markers=config["skill_path_markers"],
                        shared_core_paths=config["shared_core_paths"],
                    )
                    if loc_hits:
                        reason_text = "; ".join(v.pattern for v in loc_hits[:3])
                        runtime.finish_attempt(
                            sub_attempt,
                            "rejected_filter",
                            f"Additive locality guard rejected diff: {reason_text}",
                            parent=parent.snapshot_id,
                            candidate=candidate_id,
                        )
                        prior_feedback_lines.append(
                            f"- iter {inner_idx}: additive locality guard rejected diff ({reason_text})."
                        )
                        continue

                # Mini-eval screening on claimed + guard canaries at avg@k
                mini_summary, mini_trials = _evaluate_avg_k(
                    runtime,
                    key_prefix=f"{sub_attempt}:mini",
                    snapshot_id=candidate_id,
                    task_ids=mini_eval_tasks,
                    k_samples=int(config["mini_eval_k_samples"]),
                    metric=metric,
                    pass_threshold=float(config["pass_threshold"]),
                    attempt=sub_attempt,
                )
                if not mini_summary["complete"]:
                    runtime.fail(sub_attempt, "Mini-eval incomplete")
                    break
                for rec in mini_trials:
                    tid = str(rec.get("task_id") or "")
                    if tid:
                        trials_by_task.setdefault(tid, []).append(rec)
                for eid in mini_summary["eval_ids"]:
                    archive.add_eval_id(eid)

                deltas_info = summarize_task_deltas(
                    parent.task_rates,
                    mini_summary["task_rates"],
                    mini_eval_tasks,
                    pass_threshold=float(config["pass_threshold"]),
                )
                cand_complexity = measure_complexity(_snapshot_files(runtime, candidate_id))
                verdict = DarwinXOrchestrator._adjudicate_candidate(
                    runtime=runtime,
                    config=config,
                    archive=archive,
                    attempt_id=sub_attempt,
                    key_suffix="verdict",
                    parent_snapshot=parent.snapshot_id,
                    parent_report=parent_report,
                    variant_kind=variant_kind,
                    surface=surface,
                    k_samples=int(config["mini_eval_k_samples"]),
                    deltas_info=deltas_info,
                    guard_tasks=guard_tasks,
                    claimed_tasks=claimed_tasks,
                    parent_rates=parent.task_rates,
                    candidate_rates=mini_summary["task_rates"],
                    before_complexity=parent_complexity,
                    after_complexity=cand_complexity,
                    diff_text=diff_text,
                    analysis_summary=diagnosis.plan or diagnosis.summary,
                )

                settled = DarwinXOrchestrator._settle_candidate_attempt(
                    runtime=runtime,
                    config=config,
                    archive=archive,
                    parent=parent,
                    parent_complexity=parent_complexity,
                    attempt_id=sub_attempt,
                    step_num=step_num,
                    variant_kind=variant_kind,
                    candidate_id=candidate_id,
                    surface=surface,
                    diff_text=diff_text,
                    claimed_tasks=claimed_tasks,
                    mini_summary=mini_summary,
                    deltas_info=deltas_info,
                    cand_complexity=cand_complexity,
                    verdict=verdict,
                    eval_panel=eval_panel,
                    metric=metric,
                    trials_by_task=trials_by_task,
                )
                prior_feedback_lines.append(settled["feedback"])
                if settled["stop_inner"]:
                    break
            except BudgetExhausted:
                runtime.fail(sub_attempt, "Budget exhausted during branch attempt")
                raise

        return {"attempts_used": attempts_used}

    @staticmethod
    def _build_verdict_request(
        *,
        parent_view,
        parent_report,
        config: dict[str, Any],
        archive: DarwinXArchive,
        variant_kind: str,
        surface: str,
        k_samples: int,
        deltas_info: dict[str, Any],
        before_complexity: HarnessComplexity,
        after_complexity: HarnessComplexity,
        diff_text: str,
        analysis_summary: str,
    ) -> dict[str, Any]:
        collective = (
            archive.render_collective_knowledge(
                max_entries=int(config["ltm_max_entries"]),
                include_themes=bool(config["failure_theme"]),
            )
            if config["collective_knowledge"]
            else ""
        )
        return {
            "parent": parent_view,
            "rollout": parent_report,
            "variant_kind": variant_kind,
            "surface": surface,
            "k_samples": k_samples,
            "net_gain": deltas_info["net_gain"],
            "bounded_regression": deltas_info["bounded_regression"],
            "regression_tolerance": float(config["regression_tolerance"]),
            "complexity_block": format_complexity_delta(before_complexity, after_complexity),
            "task_deltas_block": _format_deltas_text(deltas_info["task_deltas"]),
            "diff_summary": diff_text[:2000],
            "analysis_summary": analysis_summary[:1500],
            "collective_knowledge_block": collective,
            "proposer_max_attempts": int(config["proposer_max_attempts"]),
        }

    @staticmethod
    def _finalize_verdict(
        parsed: dict[str, Any] | None,
        fallback: dict[str, Any],
        *,
        surface: str,
        config: dict[str, Any],
        deltas_info: dict[str, Any],
    ) -> dict[str, Any]:
        chosen = (
            dict(parsed)
            if isinstance(parsed, dict)
            and parsed.get("available")
            and parsed.get("decision") in ("PROMOTE", "ARCHIVE", "REJECT", "POISON")
            else dict(fallback)
        )
        new_decision, downgrade_reason = _risk_class_downgrade(
            str(chosen.get("decision") or "REJECT").upper(),
            surface=surface,
            routed_code=bool(config["routed_code"]),
            regressed_tasks=list(deltas_info.get("regressed_tasks") or ()),
        )
        if downgrade_reason is not None:
            chosen["decision"] = new_decision
            prior = str(chosen.get("rationale") or "").strip()
            chosen["rationale"] = f"{downgrade_reason}. {prior}".strip()[:400]
        return chosen

    @staticmethod
    def _adjudicate_candidate(
        *,
        runtime,
        config: dict[str, Any],
        archive: DarwinXArchive,
        attempt_id: str,
        key_suffix: str,
        parent_snapshot: str,
        parent_report: dict[str, Any],
        variant_kind: str,
        surface: str,
        k_samples: int,
        deltas_info: dict[str, Any],
        guard_tasks: list[str],
        claimed_tasks: list[str],
        parent_rates: dict[str, float],
        candidate_rates: dict[str, float],
        before_complexity: HarnessComplexity,
        after_complexity: HarnessComplexity,
        diff_text: str,
        analysis_summary: str,
    ) -> dict[str, Any]:
        fallback = _scalar_verdict(
            variant_kind=variant_kind,
            deltas_info=deltas_info,
            guard_tasks=guard_tasks,
            claimed_tasks=claimed_tasks,
            parent_rates=parent_rates,
            candidate_rates=candidate_rates,
            before_complexity=before_complexity,
            after_complexity=after_complexity,
            diff_text=diff_text,
            config=config,
        )
        if not config["reasoned_verdict"]:
            return DarwinXOrchestrator._finalize_verdict(
                None, fallback, surface=surface, config=config, deltas_info=deltas_info
            )

        verdict_request = DarwinXOrchestrator._build_verdict_request(
            parent_view=runtime.state.view(parent_snapshot),
            parent_report=parent_report,
            config=config,
            archive=archive,
            variant_kind=variant_kind,
            surface=surface,
            k_samples=k_samples,
            deltas_info=deltas_info,
            before_complexity=before_complexity,
            after_complexity=after_complexity,
            diff_text=diff_text,
            analysis_summary=analysis_summary,
        )
        parsed: dict[str, Any] | None = None
        try:
            verdict_report = runtime.compute(
                f"{attempt_id}:{key_suffix}:verdict",
                runtime.operator_spec("verdict"),
                request=verdict_request,
                target_snapshot_id=parent_snapshot,
                slot="verdict",
                role="verdict",
            )
            parsed = _parse_json_plan(verdict_report)
        except FAILURES:
            parsed = None
        return DarwinXOrchestrator._finalize_verdict(
            parsed, fallback, surface=surface, config=config, deltas_info=deltas_info
        )

    @staticmethod
    def _settle_candidate_attempt(
        *,
        runtime,
        config: dict[str, Any],
        archive: DarwinXArchive,
        parent: DarwinXNode,
        parent_complexity: HarnessComplexity,
        attempt_id: str,
        step_num: int,
        variant_kind: str,
        candidate_id: str,
        surface: str,
        diff_text: str,
        claimed_tasks: list[str],
        mini_summary: dict[str, Any],
        deltas_info: dict[str, Any],
        cand_complexity: HarnessComplexity,
        verdict: dict[str, Any],
        eval_panel: tuple[str, ...],
        metric: str,
        trials_by_task: dict[str, list[dict[str, Any]]],
        precomputed_confirm: tuple[dict[str, Any], list[dict[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        """Settle one mini-evaluated attempt: confirm/retain, QD archive, reject, or poison."""
        decision_tag = str(verdict.get("decision") or "REJECT").upper()
        rationale = str(verdict.get("rationale") or "")
        lesson = str(verdict.get("lesson") or rationale)
        next_dir = str(verdict.get("next_directive") or "")

        decision_tag, downgrade_reason = _risk_class_downgrade(
            decision_tag,
            surface=surface,
            routed_code=bool(config["routed_code"]),
            regressed_tasks=list(deltas_info.get("regressed_tasks") or ()),
        )
        if downgrade_reason is not None and downgrade_reason not in rationale:
            rationale = f"{downgrade_reason}. {rationale}".strip()[:400]

        if decision_tag == "ARCHIVE" and not _can_qd_archive(
            config=config,
            variant_kind=variant_kind,
            deltas_info=deltas_info,
            parent_rates=parent.task_rates,
            candidate_rates=mini_summary["task_rates"],
            claimed_tasks=claimed_tasks,
            before_complexity=parent_complexity,
            after_complexity=cand_complexity,
            diff_text=diff_text,
        ):
            decision_tag = "REJECT"
            rationale = (
                f"QD archive gate rejected candidate (did not satisfy qd_archive/archive_max_regressions). {rationale}"
            ).strip()[:400]

        if decision_tag == "POISON":
            reason_text = rationale or "Verifier flagged POISON"
            poison_id = archive.allocate_node_id("node")
            archive.add_node(
                DarwinXNode(
                    node_id=poison_id,
                    snapshot_id=candidate_id,
                    parent_id=parent.node_id,
                    attempt_id=attempt_id,
                    status="poisoned",
                    node_class="poisoned",
                    variant_kind=variant_kind,
                    score=0.0,
                    net_gain=0.0,
                    cumulative_gain=parent.cumulative_gain,
                    bounded_regression=0.0,
                    surface=surface,
                    rationale=reason_text,
                    created_step=step_num,
                )
            )
            archive.record_lesson(
                node_id=poison_id,
                kind="poisoned",
                surface=surface,
                variant_kind=variant_kind,
                rationale=reason_text,
                lesson=lesson or reason_text,
                next_directive=next_dir,
                improved=deltas_info["improved_tasks"],
                regressed=deltas_info["regressed_tasks"],
                max_entries=int(config["ltm_max_entries"]),
            )
            runtime.finish_attempt(
                attempt_id,
                "rejected_gate",
                f"POISON: {reason_text}",
                parent=parent.snapshot_id,
                candidate=candidate_id,
            )
            return {"stop_inner": False, "feedback": f"- {attempt_id}: POISON ({reason_text})."}

        if decision_tag == "REJECT":
            reason_text = rationale or "Rejected by verifier"
            archive.record_lesson(
                node_id=attempt_id,
                kind="rejected",
                surface=surface,
                variant_kind=variant_kind,
                rationale=reason_text,
                lesson=lesson or reason_text,
                next_directive=next_dir,
                improved=deltas_info["improved_tasks"],
                regressed=deltas_info["regressed_tasks"],
                max_entries=int(config["ltm_max_entries"]),
            )
            runtime.finish_attempt(
                attempt_id,
                "rejected_gate",
                reason_text,
                parent=parent.snapshot_id,
                candidate=candidate_id,
            )
            return {
                "stop_inner": False,
                "feedback": f"- {attempt_id}: REJECTED ({reason_text}); next: {next_dir}",
            }

        # PROMOTE (run confirmation probe per _confirm_plan) or ARCHIVE (retain QD specialist)
        final_summary = mini_summary
        final_eval_ids = list(mini_summary["eval_ids"])
        final_status = "archived"
        decision_reason = rationale or "Archived stepping stone"
        confirm_deltas = deltas_info

        if decision_tag == "PROMOTE":
            run_confirm, confirm_k = _confirm_plan(
                config,
                eval_panel=eval_panel,
                mini_task_rates=mini_summary["task_rates"],
            )
            if run_confirm:
                if precomputed_confirm is not None:
                    confirm_summary, confirm_trials = precomputed_confirm
                else:
                    confirm_summary, confirm_trials = _evaluate_avg_k(
                        runtime,
                        key_prefix=f"{attempt_id}:confirm",
                        snapshot_id=candidate_id,
                        task_ids=list(eval_panel),
                        k_samples=confirm_k,
                        metric=metric,
                        pass_threshold=float(config["pass_threshold"]),
                        attempt=attempt_id,
                    )
                if not confirm_summary.get("complete"):
                    runtime.fail(attempt_id, "Confirmation probe incomplete")
                    return {"stop_inner": False, "feedback": f"- {attempt_id}: confirmation probe incomplete."}
                final_summary = confirm_summary
                for eid in confirm_summary["eval_ids"]:
                    archive.add_eval_id(eid)
                    if eid not in final_eval_ids:
                        final_eval_ids.append(eid)
                for rec in confirm_trials:
                    tid = str(rec.get("task_id") or "")
                    if tid:
                        trials_by_task.setdefault(tid, []).append(rec)

            confirm_tasks_eval = list(final_summary["task_rates"].keys())
            confirm_deltas = summarize_task_deltas(
                parent.task_rates,
                final_summary["task_rates"],
                confirm_tasks_eval,
                pass_threshold=float(config["pass_threshold"]),
            )
            tol = float(config["regression_tolerance"])
            eff_confirm_reg = _effective_bounded_regression(
                confirm_deltas,
                guard_strict=bool(config["guard_strict"]),
                margin=float(config["regression_margin"]),
            )
            if config["specialist_contract"] and variant_kind == "ADDITIVE":
                core, periphery, _ = tier_tasks(
                    parent.solved_tasks,
                    archive.task_stats,
                    fragility_cutoff=float(config["fragility_cutoff"]),
                )
                eval_set = set(confirm_tasks_eval)
                gained_new = len(set(confirm_deltas["solved_tasks"]) - set(parent.solved_tasks))
                preserves, _lost_core = specialist_preserved(
                    set(confirm_deltas["solved_tasks"]),
                    [t for t in core if t in eval_set],
                    [t for t in periphery if t in eval_set],
                    gained_count=gained_new,
                )
            else:
                preserves = eff_confirm_reg <= tol + 1e-9

            if variant_kind == "PRUNE":
                added_lines, removed_lines = diff_line_counts(diff_text)
                confirmed_ok = preserves and removed_lines > added_lines
            elif variant_kind == "CONSOLIDATE":
                confirmed_ok = preserves and is_complexity_reduced(parent_complexity, cand_complexity)
            else:
                gain_val = confirm_deltas["net_gain"]
                extends = gain_val > 1e-9 if config["require_extension"] else gain_val >= -1e-9
                confirmed_ok = preserves and extends

            if confirmed_ok:
                final_status = "completed"
                decision_reason = (
                    f"Confirmed {variant_kind} promotion (score={final_summary['score']:.4f}, "
                    f"g={confirm_deltas['net_gain']:+.3f}, R={confirm_deltas['bounded_regression']:.3f})"
                )
            else:
                can_archive_demoted = _can_qd_archive(
                    config=config,
                    variant_kind=variant_kind,
                    deltas_info=confirm_deltas,
                    parent_rates=parent.task_rates,
                    candidate_rates=final_summary["task_rates"],
                    claimed_tasks=claimed_tasks,
                    before_complexity=parent_complexity,
                    after_complexity=cand_complexity,
                    diff_text=diff_text,
                )
                final_status = "archived" if can_archive_demoted else "rejected"
                decision_reason = (
                    f"Demoted at confirmation probe (g={confirm_deltas['net_gain']:+.3f}, "
                    f"R={confirm_deltas['bounded_regression']:.3f} vs tol={tol:.3f})"
                )

        if final_status == "rejected":
            archive.record_lesson(
                node_id=attempt_id,
                kind="rejected",
                surface=surface,
                variant_kind=variant_kind,
                rationale=decision_reason,
                lesson=lesson or decision_reason,
                next_directive=next_dir,
                improved=confirm_deltas["improved_tasks"],
                regressed=confirm_deltas["regressed_tasks"],
                max_entries=int(config["ltm_max_entries"]),
            )
            runtime.finish_attempt(
                attempt_id,
                "rejected_gate",
                decision_reason,
                parent=parent.snapshot_id,
                candidate=candidate_id,
            )
            return {"stop_inner": False, "feedback": f"- {attempt_id}: {decision_reason}"}

        sibling_solved: set[str] = set()
        for existing in archive.nodes.values():
            if existing.parent_id == parent.node_id:
                sibling_solved.update(existing.solved_tasks)

        # Record strictly measured per-task rates so mini-eval ARCHIVE nodes never mix denominators.
        measured_rates = dict(final_summary["task_rates"])
        pass_thresh = float(config["pass_threshold"])
        measured_solved = sorted(tid for tid, rate in measured_rates.items() if rate >= pass_thresh)
        measured_partial = sorted(tid for tid, rate in measured_rates.items() if 0.0 < rate < pass_thresh)
        measured_failed = sorted(tid for tid, rate in measured_rates.items() if rate < pass_thresh)

        node_class = classify_node(
            set(measured_solved),
            set(parent.solved_tasks),
            sibling_solved,
        )
        node_id = archive.allocate_node_id("node")
        node = DarwinXNode(
            node_id=node_id,
            snapshot_id=candidate_id,
            parent_id=parent.node_id,
            attempt_id=attempt_id,
            status=final_status,
            node_class=node_class,
            variant_kind=variant_kind,
            score=float(final_summary["score"]),
            net_gain=float(confirm_deltas["net_gain"]),
            cumulative_gain=round(parent.cumulative_gain + float(confirm_deltas["net_gain"]), 6),
            bounded_regression=float(confirm_deltas["bounded_regression"]),
            surface=surface,
            solved_tasks=measured_solved,
            partial_tasks=measured_partial,
            failed_tasks=measured_failed,
            improved_tasks=list(confirm_deltas["improved_tasks"]),
            regressed_tasks=list(confirm_deltas["regressed_tasks"]),
            task_rates=measured_rates,
            eval_ids=final_eval_ids,
            primary_eval_id=final_summary["primary_eval_id"],
            complexity=cand_complexity.to_dict(),
            lesson=lesson,
            rationale=decision_reason,
            created_step=step_num,
        )
        archive.add_node(node)
        archive.record_lesson(
            node_id=node_id,
            kind="promoted" if final_status == "completed" else "archived",
            surface=surface,
            variant_kind=variant_kind,
            rationale=decision_reason,
            lesson=lesson or decision_reason,
            next_directive=next_dir,
            improved=list(confirm_deltas["improved_tasks"]),
            regressed=list(confirm_deltas["regressed_tasks"]),
            max_entries=int(config["ltm_max_entries"]),
        )
        runtime.state.attach_rollout_scores(
            str(final_summary["primary_eval_id"]),
            candidate_id,
            train_metrics={metric: float(final_summary["score"])},
            train_task_scores={k: float(v) for k, v in measured_rates.items()},
            failed=False,
        )
        if final_status == "completed":
            runtime.retain(
                f"darwinx:{attempt_id}:retain",
                candidate_id,
                parents=(parent.snapshot_id,),
                kind="promoted",
                evidence_ids=(str(final_summary["primary_eval_id"]),),
                reason=decision_reason,
            )
        runtime.retain_update(
            attempt_id,
            parent.snapshot_id,
            candidate_id,
            decision_reason,
        )
        return {
            "stop_inner": final_status == "completed",
            "feedback": f"- {attempt_id}: {final_status.upper()} ({decision_reason}); next: {next_dir}",
        }

    @staticmethod
    def _run_parallel_wave(
        *,
        runtime,
        config: dict[str, Any],
        archive: DarwinXArchive,
        start_step: int,
        wave_size: int,
        eval_panel: tuple[str, ...],
        metric: str,
        trials_by_task: dict[str, list[dict[str, Any]]],
        attempt_budget: int,
    ) -> dict[str, Any]:
        """Run wave_size branches with concurrent analyze, optimize, mini-eval, verdict, and confirm."""
        active_claims: set[str] = set()
        branches: list[dict[str, Any]] = []
        root_node_obj = archive.nodes.get(archive.root_id) if archive.root_id else None
        for slot in range(wave_size):
            step_num = start_step + slot
            step_key = f"seed={runtime_seed(runtime, config)}:step={step_num}:slot={slot}"
            parent, _mode = DarwinXOrchestrator._select_parent(
                runtime,
                config,
                archive,
                step_num=step_num,
                step_key=step_key,
            )
            variant_kind = archive.draw_variant_kind(parent.node_id, step_key, config)
            claimed_tasks, target_cluster = archive.claim_tasks(
                parent=parent,
                all_train_tasks=eval_panel,
                n_tasks=int(config["n_failure_tasks"]),
                step_key=step_key,
                active_claims=active_claims,
                cluster_claim=bool(config["cluster_claim"]),
                custom_clusters=config["clusters"] or None,
            )
            active_claims.update(claimed_tasks)
            if variant_kind == "ADDITIVE" and not claimed_tasks:
                continue
            parent_ref_eval = parent.primary_eval_id or "darwinx:root:train"
            parent_report = runtime.evaluation_report(parent_ref_eval)
            root_snap = root_node_obj.snapshot_id if root_node_obj is not None else parent.snapshot_id
            lineage_diff_block = ""
            if variant_kind in ("PRUNE", "CONSOLIDATE") and parent.snapshot_id != root_snap:
                cum_diff = _compute_unified_diff(runtime, root_snap, parent.snapshot_id)
                if cum_diff:
                    lineage_diff_block = (
                        f"## Accumulated Diff Since Root (`root -> {parent.node_id}`)\n```diff\n{cum_diff}\n```"
                    )
            branches.append(
                {
                    "step_num": step_num,
                    "step_key": step_key,
                    "parent": parent,
                    "parent_ref_eval": parent_ref_eval,
                    "parent_report": parent_report,
                    "variant_kind": variant_kind,
                    "claimed_tasks": claimed_tasks,
                    "guard_tasks": [],
                    "mini_tasks": [],
                    "target_cluster": target_cluster,
                    "lineage_diff_block": lineage_diff_block,
                    "parent_complexity": (
                        HarnessComplexity.from_dict(parent.complexity)
                        if parent.complexity
                        else measure_complexity(_snapshot_files(runtime, parent.snapshot_id))
                    ),
                    "done": False,
                    "prior_feedback": [],
                }
            )

        if not branches:
            return {"attempts_used": 0}

        collective_block = (
            archive.render_collective_knowledge(
                max_entries=int(config["ltm_max_entries"]),
                include_themes=bool(config["failure_theme"]),
            )
            if config["collective_knowledge"]
            else ""
        )

        # Inner iterations executed concurrently across wave branches
        max_iters = int(config["max_loop_iters"])
        attempts_used = 0
        for inner_idx in range(1, max_iters + 1):
            if runtime.stop_reason():
                break

            active_branches: list[dict[str, Any]] = []
            open_attempts: set[str] = set()
            for br in branches:
                if br["done"] or attempts_used >= attempt_budget:
                    continue
                canary_key = br["step_key"] if inner_idx == 1 else f"{br['step_key']}:iter={inner_idx}"
                guard_tasks = (
                    archive.pick_guard_canaries(
                        passing_tasks=br["parent"].solved_tasks,
                        claimed_tasks=br["claimed_tasks"],
                        guard_count=int(config["guard_count"]),
                        step_key=canary_key,
                        custom_clusters=config["clusters"] or None,
                    )
                    if config["guard_enabled"]
                    else []
                )
                mini_tasks = list(dict.fromkeys([*br["claimed_tasks"], *guard_tasks]))
                if not mini_tasks:
                    mini_tasks = list(eval_panel[: max(1, int(config["n_failure_tasks"]))])
                br["guard_tasks"] = guard_tasks
                br["mini_tasks"] = mini_tasks
                step_num = br["step_num"]
                sub_attempt = f"attempt-{step_num}" if inner_idx == 1 else f"attempt-{step_num}-i{inner_idx}"
                runtime.start(sub_attempt, parent=br["parent"].snapshot_id)
                br["sub_attempt"] = sub_attempt
                open_attempts.add(sub_attempt)
                attempts_used += 1
                active_branches.append(br)
            if not active_branches:
                break

            try:
                analyze_jobs = []
                for br in active_branches:
                    parent = br["parent"]
                    variant_kind = br["variant_kind"]
                    if config["preserve_extend"] and variant_kind == "ADDITIVE":
                        if config["specialist_contract"]:
                            core, _peri, peri_ev = tier_tasks(
                                parent.solved_tasks,
                                archive.task_stats,
                                fragility_cutoff=float(config["fragility_cutoff"]),
                            )
                            preserve_block = build_specialist_contract(
                                core, peri_ev, br["claimed_tasks"], kind="mutation"
                            )
                        else:
                            preserve_block = build_preserve_extend_contract(
                                parent.solved_tasks, br["claimed_tasks"], kind="mutation"
                            )
                    else:
                        preserve_block = ""
                    br["preserve_block"] = preserve_block
                    lineage_summary = " -> ".join(
                        f"{n.node_id}[{n.variant_kind}:{n.score:.3f}]" for n in archive.lineage_nodes(parent.node_id)
                    )
                    analyze_request = DiagnoseInput(
                        parent=runtime.state.view(br["parent"].snapshot_id),
                        rollout=br["parent_report"],
                        stage_notes={
                            "variant_kind": variant_kind,
                            "objective": str(runtime.config.get("objective") or "Improve reusable harness capability."),
                            "step_idx": br["step_num"],
                            "inner_iter": inner_idx,
                            "max_loop_iters": max_iters,
                            "parent_node_id": parent.node_id,
                            "parent_score": round(parent.score, 4),
                            "parent_cum_gain": round(parent.cumulative_gain, 4),
                            "parent_depth": archive.lineage_depth(parent.node_id),
                            "claimed_tasks": tuple(br["claimed_tasks"]),
                            "guard_tasks": tuple(br["guard_tasks"]),
                            "solved_tasks": tuple(parent.solved_tasks[:24]),
                            "target_cluster": br["target_cluster"] or "general",
                            "complexity_summary": json.dumps(br["parent_complexity"].to_dict()),
                            "lineage_summary": lineage_summary,
                            "lineage_diff_block": br["lineage_diff_block"],
                            "preserve_extend_block": preserve_block,
                            "routed_code_block": (
                                build_routed_code_contract(br["target_cluster"])
                                if config["routed_code"] and variant_kind == "ADDITIVE"
                                else ""
                            ),
                            "collective_knowledge_block": collective_block,
                            "self_contrast_block": (
                                build_self_contrast_block(
                                    br["claimed_tasks"],
                                    trials_by_task,
                                    pass_threshold=float(config["pass_threshold"]),
                                )
                                if config["self_contrast"]
                                else ""
                            ),
                            "prior_feedback_block": (
                                "## Feedback From Earlier Inner Iterations\n" + "\n".join(br["prior_feedback"][-4:])
                                if br["prior_feedback"]
                                else ""
                            ),
                            "train_evidence": _format_train_evidence(
                                trials_by_task,
                                br["mini_tasks"],
                                max_traces=int(config["max_traces_per_candidate"]),
                                max_trace_chars=int(config["max_trace_chars"]),
                            ),
                            "max_evidence_chars": int(config["max_evidence_chars"]),
                            "proposer_max_attempts": int(config["proposer_max_attempts"]),
                        },
                    )
                    sub_att = br["sub_attempt"]
                    analyze_jobs.append((sub_att, (br, analyze_request)))

                diagnose_spec = runtime.operator_spec("diagnose")
                optimize_spec = runtime.operator_spec("optimize")
                filter_spec = runtime.operator_spec("filter")
                analyze_res = _run_parallel_jobs(
                    runtime,
                    analyze_jobs,
                    wave_size,
                    lambda att, pair, spec=diagnose_spec: runtime.submit_compute(
                        f"{att}:analyze",
                        spec,
                        request=pair[1],
                        target_snapshot_id=pair[0]["parent"].snapshot_id,
                        slot="diagnose",
                        role="diagnose",
                    ),
                    sequential_fallback=lambda att, pair, spec=diagnose_spec: runtime.compute(
                        f"{att}:analyze",
                        spec,
                        request=pair[1],
                        target_snapshot_id=pair[0]["parent"].snapshot_id,
                        slot="diagnose",
                        role="diagnose",
                    ),
                )

                opt_jobs = []
                for br in active_branches:
                    sub_att = br["sub_attempt"]
                    res = analyze_res[sub_att]
                    if res.failed:
                        if isinstance(res.error, BudgetExhausted):
                            raise res.error
                        runtime.fail(sub_att, f"DarwinX analyze failed: {res.error}")
                        open_attempts.discard(sub_att)
                        br["prior_feedback"].append(f"- iter {inner_idx} analyze failed: {res.error}")
                        continue
                    br["last_diagnosis"] = res.value
                    opt_jobs.append((sub_att, (br, res.value)))

                if not opt_jobs:
                    continue

                opt_res = _run_parallel_jobs(
                    runtime,
                    opt_jobs,
                    wave_size,
                    lambda att, pair, spec=optimize_spec: runtime.submit_edit(
                        f"{att}:optimize",
                        pair[0]["parent"].snapshot_id,
                        spec,
                        request=pair[1],
                        origin_parent_id=pair[0]["parent"].snapshot_id,
                        slot="optimize",
                    ),
                    sequential_fallback=lambda att, pair, spec=optimize_spec: runtime.edit(
                        f"{att}:optimize",
                        pair[0]["parent"].snapshot_id,
                        spec,
                        request=pair[1],
                        origin_parent_id=pair[0]["parent"].snapshot_id,
                        slot="optimize",
                    ),
                )

                ready_for_eval: list[dict[str, Any]] = []
                for br in active_branches:
                    sub_att = br["sub_attempt"]
                    if sub_att not in opt_res:
                        continue
                    res = opt_res[sub_att]
                    if res.failed:
                        if isinstance(res.error, BudgetExhausted):
                            raise res.error
                        runtime.fail(sub_att, f"DarwinX optimize failed: {res.error}")
                        open_attempts.discard(sub_att)
                        br["prior_feedback"].append(f"- iter {inner_idx} optimize failed: {res.error}")
                        continue
                    cand_snap, receipt = res.value
                    parent_snap = br["parent"].snapshot_id
                    mutation, diff_obj = _mutation_from_edit(runtime, parent_snap, cand_snap, receipt)
                    cand_id = mutation.get("snapshot_id")
                    if cand_id is None or cand_id == parent_snap:
                        _finish_no_edit(
                            runtime,
                            sub_att,
                            br["parent"],
                            archive.root_id,
                            f"DarwinX step {br['step_num']} iter {inner_idx} produced no edits",
                        )
                        open_attempts.discard(sub_att)
                        br["prior_feedback"].append(f"- iter {inner_idx}: no edits produced.")
                        continue
                    runtime.record_candidate(
                        sub_att,
                        parent_snap,
                        mutation,
                        br["parent_report"],
                        reference_evaluations=[br["parent_ref_eval"]],
                    )
                    try:
                        flt = runtime.compute(
                            f"{sub_att}:filter",
                            filter_spec,
                            request=FilterInput(
                                parent=runtime.state.view(parent_snap),
                                candidate=runtime.state.view(cand_id),
                                diff=diff_obj,
                                rollout=br["parent_report"],
                            ),
                            target_snapshot_id=cand_id,
                            slot="filter",
                            role="filter",
                        )
                    except FAILURES as exc:
                        runtime.fail(sub_att, f"DarwinX filter error: {exc}")
                        open_attempts.discard(sub_att)
                        br["prior_feedback"].append(f"- iter {inner_idx}: filter error ({exc}).")
                        continue

                    if not flt.accepted:
                        runtime.finish_attempt(
                            sub_att,
                            "rejected_filter",
                            f"Rejected by filter: {flt.reason}",
                            parent=parent_snap,
                            candidate=cand_id,
                        )
                        open_attempts.discard(sub_att)
                        br["prior_feedback"].append(f"- iter {inner_idx}: filter rejected ({flt.reason}).")
                        continue

                    diff_text = _compute_unified_diff(runtime, parent_snap, cand_id)
                    surface = classify_diff_surface(
                        diff_text,
                        skill_markers=config["skill_path_markers"],
                        shared_core_paths=config["shared_core_paths"],
                    )
                    if config["anti_cheat"]:
                        hits = scan_anti_cheat(diff_text)
                        if hits:
                            reason_text = "; ".join(v.pattern for v in hits[:3])
                            poison_id = archive.allocate_node_id("node")
                            archive.record_lesson(
                                node_id=poison_id,
                                kind="poisoned",
                                surface=surface,
                                variant_kind=br["variant_kind"],
                                rationale=reason_text,
                                lesson=f"Anti-cheat rejected tampering attempt: {reason_text}",
                                next_directive="Never weaken verification checks or hardcode task answers.",
                                improved=[],
                                regressed=[],
                                max_entries=int(config["ltm_max_entries"]),
                            )
                            archive.add_node(
                                DarwinXNode(
                                    node_id=poison_id,
                                    snapshot_id=cand_id,
                                    parent_id=br["parent"].node_id,
                                    attempt_id=sub_att,
                                    status="poisoned",
                                    node_class="poisoned",
                                    variant_kind=br["variant_kind"],
                                    score=0.0,
                                    net_gain=0.0,
                                    cumulative_gain=br["parent"].cumulative_gain,
                                    bounded_regression=0.0,
                                    surface=surface,
                                    rationale=reason_text,
                                    created_step=br["step_num"],
                                )
                            )
                            runtime.finish_attempt(
                                sub_att,
                                "rejected_filter",
                                f"Poisoned by anti-cheat: {reason_text}",
                                parent=parent_snap,
                                candidate=cand_id,
                            )
                            open_attempts.discard(sub_att)
                            br["prior_feedback"].append(f"- iter {inner_idx}: POISONED ({reason_text}).")
                            continue
                    if config["overfit_guard"] and scan_overfitting(
                        diff_text,
                        claimed_tasks=br["claimed_tasks"],
                        verifier_outputs=_collect_verifier_outputs(trials_by_task, br["claimed_tasks"]),
                    ):
                        runtime.finish_attempt(
                            sub_att,
                            "rejected_filter",
                            "Overfitting guard rejected diff",
                            parent=parent_snap,
                            candidate=cand_id,
                        )
                        open_attempts.discard(sub_att)
                        br["prior_feedback"].append(f"- iter {inner_idx}: overfitting guard rejected diff.")
                        continue
                    if config["additive_scope"] and br["variant_kind"] == "ADDITIVE":
                        loc_hits = scan_locality(
                            diff_text,
                            max_deletions=int(config["max_deletions"]),
                            shared_core_churn_budget=int(config["shared_core_churn_budget"]),
                            new_core_file_churn_budget=int(config["new_core_file_churn_budget"]),
                            skill_markers=config["skill_path_markers"],
                            shared_core_paths=config["shared_core_paths"],
                        )
                        if loc_hits:
                            runtime.finish_attempt(
                                sub_att,
                                "rejected_filter",
                                "Additive locality guard rejected diff",
                                parent=parent_snap,
                                candidate=cand_id,
                            )
                            open_attempts.discard(sub_att)
                            br["prior_feedback"].append(f"- iter {inner_idx}: locality guard rejected diff.")
                            continue
                    br["pending_candidate"] = {
                        "snapshot_id": cand_id,
                        "mutation": mutation,
                        "diff_text": diff_text,
                        "surface": surface,
                    }
                    ready_for_eval.append(br)

                if not ready_for_eval:
                    continue

                # Concurrent mini-eval across ready branches (and extra samples if k > 1)
                k_samples = int(config["mini_eval_k_samples"])
                eval_reports_by_branch: dict[str, list[dict[str, Any]]] = {
                    br["sub_attempt"]: [] for br in ready_for_eval
                }
                eval_ids_by_branch: dict[str, list[str]] = {br["sub_attempt"]: [] for br in ready_for_eval}
                for s_idx in range(k_samples):
                    eval_jobs = [
                        (
                            br["sub_attempt"],
                            (
                                f"{br['sub_attempt']}:mini" if s_idx == 0 else f"{br['sub_attempt']}:mini:s{s_idx}",
                                br["pending_candidate"]["snapshot_id"],
                                tuple(br["mini_tasks"]),
                            ),
                        )
                        for br in ready_for_eval
                    ]
                    e_res = _run_parallel_jobs(
                        runtime,
                        eval_jobs,
                        wave_size,
                        lambda att, spec: runtime.submit_evaluation(
                            spec[0], spec[1], "train", attempt=att, task_ids=spec[2]
                        ),
                        sequential_fallback=lambda att, spec: runtime.evaluate(
                            spec[0], spec[1], "train", attempt=att, task_ids=spec[2]
                        ),
                    )
                    for br in ready_for_eval:
                        sub_att = br["sub_attempt"]
                        res = e_res[sub_att]
                        if res.failed:
                            if isinstance(res.error, BudgetExhausted):
                                raise res.error
                            continue
                        rep = res.value
                        if rep.get("complete"):
                            eval_reports_by_branch.setdefault(sub_att, []).append(rep)
                            eid = f"{sub_att}:mini" if s_idx == 0 else f"{sub_att}:mini:s{s_idx}"
                            eval_ids_by_branch.setdefault(sub_att, []).append(eid)
                            archive.add_eval_id(eid)

                # Prepare per-branch deltas and submit reasoned verdicts concurrently
                evaluated_branches: list[dict[str, Any]] = []
                verdict_jobs = []
                for br in ready_for_eval:
                    sub_att = br["sub_attempt"]
                    reps = eval_reports_by_branch.get(sub_att) or []
                    if len(reps) < k_samples:
                        runtime.fail(sub_att, "Mini-eval incomplete")
                        open_attempts.discard(sub_att)
                        continue
                    per_task_scores: dict[str, list[float]] = {}
                    for rep in reps:
                        for rec in extract_trial_records_from_report(rep, metric):
                            tid = str(rec.get("task_id") or "")
                            if tid:
                                per_task_scores.setdefault(tid, []).append(float(rec.get("score", 0.0)))
                                trials_by_task.setdefault(tid, []).append(rec)
                    task_rates = {
                        tid: round(
                            sum(per_task_scores.get(tid, (0.0,))) / max(1, len(per_task_scores.get(tid, ()))),
                            6,
                        )
                        for tid in br["mini_tasks"]
                    }
                    branch_eval_ids = eval_ids_by_branch.get(sub_att, [])
                    br["mini_summary"] = {
                        "complete": True,
                        "eval_ids": branch_eval_ids,
                        "primary_eval_id": branch_eval_ids[0] if branch_eval_ids else None,
                        "score": round(sum(task_rates.values()) / max(1, len(br["mini_tasks"])), 6),
                        "task_rates": task_rates,
                    }
                    br["deltas_info"] = summarize_task_deltas(
                        br["parent"].task_rates,
                        task_rates,
                        br["mini_tasks"],
                        pass_threshold=float(config["pass_threshold"]),
                    )
                    cand_id = br["pending_candidate"]["snapshot_id"]
                    br["cand_complexity"] = measure_complexity(_snapshot_files(runtime, cand_id))
                    br["fallback_verdict"] = _scalar_verdict(
                        variant_kind=br["variant_kind"],
                        deltas_info=br["deltas_info"],
                        guard_tasks=br["guard_tasks"],
                        claimed_tasks=br["claimed_tasks"],
                        parent_rates=br["parent"].task_rates,
                        candidate_rates=task_rates,
                        before_complexity=br["parent_complexity"],
                        after_complexity=br["cand_complexity"],
                        diff_text=br["pending_candidate"]["diff_text"],
                        config=config,
                    )
                    evaluated_branches.append(br)
                    if config["reasoned_verdict"]:
                        v_req = DarwinXOrchestrator._build_verdict_request(
                            parent_view=runtime.state.view(br["parent"].snapshot_id),
                            parent_report=br["parent_report"],
                            config=config,
                            archive=archive,
                            variant_kind=br["variant_kind"],
                            surface=br["pending_candidate"]["surface"],
                            k_samples=k_samples,
                            deltas_info=br["deltas_info"],
                            before_complexity=br["parent_complexity"],
                            after_complexity=br["cand_complexity"],
                            diff_text=br["pending_candidate"]["diff_text"],
                            analysis_summary=br["last_diagnosis"].plan or br["last_diagnosis"].summary,
                        )
                        verdict_jobs.append((sub_att, (br, v_req)))

                verdict_spec = runtime.operator_spec("verdict")
                verdict_res = (
                    _run_parallel_jobs(
                        runtime,
                        verdict_jobs,
                        wave_size,
                        lambda att, pair, spec=verdict_spec: runtime.submit_compute(
                            f"{att}:verdict:verdict",
                            spec,
                            request=pair[1],
                            target_snapshot_id=pair[0]["parent"].snapshot_id,
                            slot="verdict",
                            role="verdict",
                        ),
                        sequential_fallback=lambda att, pair, spec=verdict_spec: runtime.compute(
                            f"{att}:verdict:verdict",
                            spec,
                            request=pair[1],
                            target_snapshot_id=pair[0]["parent"].snapshot_id,
                            slot="verdict",
                            role="verdict",
                        ),
                    )
                    if verdict_jobs
                    else {}
                )

                # Resolve verdicts and batch confirmation probes concurrently across PROMOTE branches
                confirm_candidates: list[tuple[dict[str, Any], int]] = []
                for br in evaluated_branches:
                    sub_att = br["sub_attempt"]
                    parsed_v: dict[str, Any] | None = None
                    if sub_att in verdict_res:
                        v_call = verdict_res[sub_att]
                        if v_call.failed:
                            if isinstance(v_call.error, BudgetExhausted):
                                raise v_call.error
                        else:
                            parsed_v = _parse_json_plan(v_call.value)
                    verdict = DarwinXOrchestrator._finalize_verdict(
                        parsed_v,
                        br["fallback_verdict"],
                        surface=br["pending_candidate"]["surface"],
                        config=config,
                        deltas_info=br["deltas_info"],
                    )
                    br["verdict"] = verdict
                    if str(verdict.get("decision") or "").upper() == "PROMOTE":
                        run_confirm, confirm_k = _confirm_plan(
                            config,
                            eval_panel=eval_panel,
                            mini_task_rates=br["mini_summary"]["task_rates"],
                        )
                        if run_confirm:
                            confirm_candidates.append((br, confirm_k))

                precomputed_confirms: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]] = {}
                if confirm_candidates:
                    max_ck = max(ck for _, ck in confirm_candidates)
                    c_reports: dict[str, list[dict[str, Any]]] = {
                        br["sub_attempt"]: [] for br, _ in confirm_candidates
                    }
                    c_eval_ids: dict[str, list[str]] = {br["sub_attempt"]: [] for br, _ in confirm_candidates}
                    for s_idx in range(max_ck):
                        c_jobs = [
                            (
                                br["sub_attempt"],
                                (
                                    f"{br['sub_attempt']}:confirm"
                                    if s_idx == 0
                                    else f"{br['sub_attempt']}:confirm:s{s_idx}",
                                    br["pending_candidate"]["snapshot_id"],
                                    tuple(eval_panel),
                                ),
                            )
                            for br, ck in confirm_candidates
                            if s_idx < ck
                        ]
                        c_res = _run_parallel_jobs(
                            runtime,
                            c_jobs,
                            wave_size,
                            lambda att, spec: runtime.submit_evaluation(
                                spec[0], spec[1], "train", attempt=att, task_ids=spec[2]
                            ),
                            sequential_fallback=lambda att, spec: runtime.evaluate(
                                spec[0], spec[1], "train", attempt=att, task_ids=spec[2]
                            ),
                        )
                        for att, spec in c_jobs:
                            res = c_res[att]
                            if res.failed:
                                if isinstance(res.error, BudgetExhausted):
                                    raise res.error
                                continue
                            rep = res.value
                            if rep.get("complete"):
                                c_reports.setdefault(att, []).append(rep)
                                c_eval_ids.setdefault(att, []).append(spec[0])
                    pass_thresh = float(config["pass_threshold"])
                    for br, ck in confirm_candidates:
                        att = br["sub_attempt"]
                        reps = c_reports.get(att) or []
                        att_eval_ids = c_eval_ids.get(att, [])
                        if len(reps) < ck:
                            precomputed_confirms[att] = (
                                {"complete": False, "eval_ids": att_eval_ids, "reports": reps},
                                [],
                            )
                            continue
                        per_task_scores: dict[str, list[float]] = {}
                        c_trials: list[dict[str, Any]] = []
                        for rep in reps:
                            trials = extract_trial_records_from_report(rep, metric)
                            c_trials.extend(trials)
                            for tr in trials:
                                tid = str(tr.get("task_id") or "")
                                if tid:
                                    per_task_scores.setdefault(tid, []).append(float(tr.get("score", 0.0)))
                        c_rates: dict[str, float] = {}
                        c_solved: list[str] = []
                        c_partial: list[str] = []
                        c_failed: list[str] = []
                        for tid in eval_panel:
                            samples = per_task_scores.get(tid) or []
                            rate = sum(samples) / len(samples) if samples else 0.0
                            c_rates[tid] = round(rate, 6)
                            if rate >= pass_thresh:
                                c_solved.append(tid)
                            else:
                                c_failed.append(tid)
                                if rate > 0.0:
                                    c_partial.append(tid)
                        c_summary = {
                            "complete": True,
                            "eval_ids": att_eval_ids,
                            "primary_eval_id": att_eval_ids[0] if att_eval_ids else None,
                            "reports": reps,
                            "score": round(sum(c_rates.values()) / max(1, len(eval_panel)), 6),
                            "task_rates": c_rates,
                            "solved_tasks": c_solved,
                            "partial_tasks": c_partial,
                            "failed_tasks": c_failed,
                        }
                        precomputed_confirms[att] = (c_summary, c_trials)

                for br in evaluated_branches:
                    sub_att = br["sub_attempt"]
                    cand_id = br["pending_candidate"]["snapshot_id"]
                    settled = DarwinXOrchestrator._settle_candidate_attempt(
                        runtime=runtime,
                        config=config,
                        archive=archive,
                        parent=br["parent"],
                        parent_complexity=br["parent_complexity"],
                        attempt_id=sub_att,
                        step_num=br["step_num"],
                        variant_kind=br["variant_kind"],
                        candidate_id=cand_id,
                        surface=br["pending_candidate"]["surface"],
                        diff_text=br["pending_candidate"]["diff_text"],
                        claimed_tasks=br["claimed_tasks"],
                        mini_summary=br["mini_summary"],
                        deltas_info=br["deltas_info"],
                        cand_complexity=br["cand_complexity"],
                        verdict=br["verdict"],
                        eval_panel=eval_panel,
                        metric=metric,
                        trials_by_task=trials_by_task,
                        precomputed_confirm=precomputed_confirms.get(sub_att),
                    )
                    open_attempts.discard(sub_att)
                    br["prior_feedback"].append(settled["feedback"])
                    if settled["stop_inner"]:
                        br["done"] = True
            except BudgetExhausted:
                for dangling in sorted(open_attempts):
                    runtime.fail(dangling, "Budget exhausted during parallel wave", stage="diagnose")
                raise

        return {"attempts_used": attempts_used}

    @staticmethod
    def _run_recombination_step(
        *,
        runtime,
        config: dict[str, Any],
        archive: DarwinXArchive,
        merge_idx: int,
        step_num: int,
        eval_panel: tuple[str, ...],
        metric: str,
        trials_by_task: dict[str, list[dict[str, Any]]],
    ) -> bool:
        """Recombine complementary specialists into one inherited child node (Section 2.3)."""
        group = archive.select_merge_group(max_parents=int(config["merge_max_parents"]))
        if group is None:
            return False
        primary, secondaries = group
        all_parents = [primary, *secondaries]
        archive.mark_merge_attempted([n.node_id for n in all_parents])

        attempt_id = f"attempt-{step_num}-merge-{merge_idx}"
        runtime.start(attempt_id, parent=primary.snapshot_id)
        try:
            primary_eval = primary.primary_eval_id or "darwinx:root:train"
            primary_report = runtime.evaluation_report(primary_eval)
            ref_evals = list(
                dict.fromkeys([primary_eval, *(s.primary_eval_id for s in secondaries if s.primary_eval_id)])
            )
            additional_sources = [s.attempt_id for s in secondaries if s.attempt_id]

            union_solved = sorted({t for node in all_parents for t in node.solved_tasks})
            remaining_targets = [t for t in eval_panel if t not in set(union_solved)]

            if config["specialist_contract"]:
                core, periphery, peri_ev = tier_tasks(
                    union_solved,
                    archive.task_stats,
                    fragility_cutoff=float(config["fragility_cutoff"]),
                )
                merge_contract = build_specialist_contract(core, peri_ev, remaining_targets, kind="recombination")
            else:
                core, periphery = union_solved, []
                merge_contract = build_preserve_extend_contract(union_solved, remaining_targets, kind="recombination")

            root_node_obj = archive.nodes.get(archive.root_id) if archive.root_id else None
            root_snap = root_node_obj.snapshot_id if root_node_obj is not None else primary.snapshot_id
            diff_blocks: list[str] = []
            sec_summary_parts: list[str] = []
            primary_solved_set = set(primary.solved_tasks)
            for sec in secondaries:
                unique_wins = sorted(set(sec.solved_tasks) - primary_solved_set)
                sec_summary_parts.append(f"{sec.node_id} (score={sec.score:.4f}, unique_wins={unique_wins})")
                sec_diff = _compute_unified_diff(runtime, root_snap, sec.snapshot_id)
                diff_blocks.append(f"### Diff from {sec.node_id}\n```diff\n{sec_diff or '(no diff)'}\n```")

            collective = (
                archive.render_collective_knowledge(
                    max_entries=int(config["ltm_max_entries"]),
                    include_themes=bool(config["failure_theme"]),
                )
                if config["collective_knowledge"]
                else ""
            )
            parent_view = runtime.state.view(primary.snapshot_id)
            plan_request = {
                "mode": "merge_plan",
                "parent": parent_view,
                "parent_ids": (primary.snapshot_id, secondaries[0].snapshot_id),
                "objective": str(runtime.config.get("objective") or "Recombine complementary parents."),
                "step_idx": step_num,
                "primary_id": primary.node_id,
                "primary_score": round(primary.score, 4),
                "primary_unique": tuple(
                    sorted(primary_solved_set - {t for s in secondaries for t in s.solved_tasks})
                ),
                "secondary_summary": "; ".join(sec_summary_parts),
                "merge_contract_block": merge_contract,
                "collective_knowledge_block": collective,
                "secondary_diffs": "\n\n".join(diff_blocks),
                "union_tasks": tuple(union_solved),
                "max_evidence_chars": int(config["max_evidence_chars"]),
                "proposer_max_attempts": int(config["proposer_max_attempts"]),
            }
            try:
                merge_task = runtime.compute(
                    f"{attempt_id}:plan",
                    runtime.operator_spec("merge_planner"),
                    request=plan_request,
                    target_snapshot_id=primary.snapshot_id,
                    slot="merge_planner",
                    role="merge_planner",
                )
                plan_text = str(getattr(merge_task, "instruction", "") or "")
                finding = DiagnosticFinding(
                    observation=f"DarwinX recombination plan anchored at {primary.node_id}",
                    hypothesis=plan_text[:500],
                    task_ids=tuple(str(t) for t in union_solved[:12]),
                    paths=tuple(sorted(parent_view.files)[:8]),
                    components=(),
                    insufficient_evidence="",
                )
                summary_parts = [f"DarwinX merge plan (step {step_num})", plan_text]
                if merge_contract.strip():
                    summary_parts.append(merge_contract.strip())
                diagnosis = DiagnosisReport(
                    parent_snapshot_id=primary.snapshot_id,
                    summary="\n\n".join(summary_parts),
                    findings=(finding,),
                    plan=plan_text,
                )
                cand_snap, receipt = runtime.edit(
                    f"{attempt_id}:optimize",
                    primary.snapshot_id,
                    runtime.operator_spec("optimize"),
                    request=diagnosis,
                    origin_parent_id=primary.snapshot_id,
                    slot="optimize",
                )
                mutation, diff_obj = _mutation_from_edit(runtime, primary.snapshot_id, cand_snap, receipt)
            except FAILURES as exc:
                runtime.fail(attempt_id, f"Recombination failed: {exc}", stage="diagnose")
                return True

            cand_id = mutation.get("snapshot_id")
            if cand_id is None or cand_id == primary.snapshot_id:
                if primary.node_id == archive.root_id:
                    runtime.finish_attempt(
                        attempt_id,
                        "no_change",
                        "Recombination produced no edits",
                        parent=primary.snapshot_id,
                    )
                else:
                    runtime.fail(attempt_id, "Recombination produced no edits", stage="diagnose")
                return True

            runtime.record_candidate(
                attempt_id,
                primary.snapshot_id,
                mutation,
                primary_report,
                additional_sources=additional_sources,
                reference_evaluations=ref_evals,
            )
            try:
                flt = runtime.compute(
                    f"{attempt_id}:filter",
                    runtime.operator_spec("filter"),
                    request=FilterInput(
                        parent=runtime.state.view(primary.snapshot_id),
                        candidate=runtime.state.view(cand_id),
                        diff=diff_obj,
                        rollout=primary_report,
                    ),
                    target_snapshot_id=cand_id,
                    slot="filter",
                    role="filter",
                )
            except FAILURES as exc:
                runtime.fail(attempt_id, f"Recombination filter error: {exc}")
                return True
            if not flt.accepted:
                runtime.finish_attempt(
                    attempt_id,
                    "rejected_filter",
                    f"Recombination rejected by filter: {flt.reason}",
                    parent=primary.snapshot_id,
                    candidate=cand_id,
                )
                return True

            diff_text = _compute_unified_diff(runtime, primary.snapshot_id, cand_id)
            merge_surface = classify_diff_surface(
                diff_text,
                skill_markers=config["skill_path_markers"],
                shared_core_paths=config["shared_core_paths"],
            )
            if config["anti_cheat"]:
                hits = scan_anti_cheat(diff_text)
                if hits:
                    reason_text = "; ".join(v.pattern for v in hits[:3])
                    poison_id = archive.allocate_node_id("merge")
                    archive.add_node(
                        DarwinXNode(
                            node_id=poison_id,
                            snapshot_id=cand_id,
                            parent_id=primary.node_id,
                            secondary_parent_ids=[s.node_id for s in secondaries],
                            attempt_id=attempt_id,
                            status="poisoned",
                            node_class="poisoned",
                            variant_kind="MERGE",
                            score=0.0,
                            net_gain=0.0,
                            cumulative_gain=primary.cumulative_gain,
                            bounded_regression=0.0,
                            surface=merge_surface,
                            rationale=reason_text,
                            created_step=step_num,
                        )
                    )
                    archive.record_lesson(
                        node_id=poison_id,
                        kind="poisoned",
                        surface=merge_surface,
                        variant_kind="MERGE",
                        rationale=reason_text,
                        lesson=f"Anti-cheat rejected merge tampering attempt: {reason_text}",
                        next_directive="Never weaken verification checks or hardcode task answers during merge.",
                        improved=[],
                        regressed=[],
                        max_entries=int(config["ltm_max_entries"]),
                    )
                    runtime.record_candidate(
                        attempt_id,
                        primary.snapshot_id,
                        mutation,
                        primary_report,
                        additional_sources=additional_sources,
                        reference_evaluations=ref_evals,
                    )
                    runtime.finish_attempt(
                        attempt_id,
                        "rejected_filter",
                        f"Recombination rejected by anti-cheat: {reason_text}",
                        parent=primary.snapshot_id,
                        candidate=cand_id,
                    )
                    return True

            runtime.record_candidate(
                attempt_id,
                primary.snapshot_id,
                mutation,
                primary_report,
                additional_sources=additional_sources,
                reference_evaluations=ref_evals,
            )

            merge_eval_summary, merge_trials = _evaluate_avg_k(
                runtime,
                key_prefix=f"{attempt_id}:confirm",
                snapshot_id=cand_id,
                task_ids=eval_panel,
                k_samples=int(config["confirm_k_samples"]),
                metric=metric,
                pass_threshold=float(config["pass_threshold"]),
                attempt=attempt_id,
            )
            if not merge_eval_summary["complete"]:
                runtime.fail(attempt_id, "Recombination confirmation evaluation incomplete")
                return True
            for eid in merge_eval_summary["eval_ids"]:
                archive.add_eval_id(eid)
            for rec in merge_trials:
                tid = str(rec.get("task_id") or "")
                if tid:
                    trials_by_task.setdefault(tid, []).append(rec)

            child_solved = set(merge_eval_summary["solved_tasks"])
            union_in_panel = [t for t in union_solved if t in set(eval_panel)]
            gained_beyond_primary = len(child_solved - primary_solved_set)

            if config["specialist_contract"]:
                core_in_panel = [t for t in core if t in set(eval_panel)]
                peri_in_panel = [t for t in periphery if t in set(eval_panel)]
                kept_union, lost_core = specialist_preserved(
                    child_solved, core_in_panel, peri_in_panel, gained_count=gained_beyond_primary
                )
                best_parent_solved = max(len(n.solved_tasks) for n in all_parents)
                merge_ok = kept_union and not lost_core and len(child_solved) >= best_parent_solved
            else:
                lost_union = sorted(set(union_in_panel) - child_solved)
                merge_ok = len(lost_union) == 0

            deltas_vs_primary = summarize_task_deltas(
                primary.task_rates,
                merge_eval_summary["task_rates"],
                list(eval_panel),
                pass_threshold=float(config["pass_threshold"]),
            )
            status = "completed" if merge_ok else ("archived" if config["qd_archive"] else "no_change")
            decision_reason = (
                f"Recombination of {[n.node_id for n in all_parents]} "
                f"{'covered union and promoted' if merge_ok else 'did not cover full parent union'} "
                f"(score={merge_eval_summary['score']:.4f})"
            )
            cand_complexity = measure_complexity(_snapshot_files(runtime, cand_id))
            node_id = archive.allocate_node_id("merge")
            node = DarwinXNode(
                node_id=node_id,
                snapshot_id=cand_id,
                parent_id=primary.node_id,
                secondary_parent_ids=[s.node_id for s in secondaries],
                attempt_id=attempt_id,
                status=status,
                node_class="improver" if merge_ok else "archived",
                variant_kind="MERGE",
                score=float(merge_eval_summary["score"]),
                net_gain=float(deltas_vs_primary["net_gain"]),
                cumulative_gain=round(primary.cumulative_gain + float(deltas_vs_primary["net_gain"]), 6),
                bounded_regression=float(deltas_vs_primary["bounded_regression"]),
                surface=merge_surface,
                solved_tasks=list(merge_eval_summary["solved_tasks"]),
                partial_tasks=list(merge_eval_summary["partial_tasks"]),
                failed_tasks=list(merge_eval_summary["failed_tasks"]),
                improved_tasks=list(deltas_vs_primary["improved_tasks"]),
                regressed_tasks=list(deltas_vs_primary["regressed_tasks"]),
                task_rates=dict(merge_eval_summary["task_rates"]),
                eval_ids=list(merge_eval_summary["eval_ids"]),
                primary_eval_id=merge_eval_summary["primary_eval_id"],
                complexity=cand_complexity.to_dict(),
                lesson=decision_reason,
                rationale=decision_reason,
                created_step=step_num,
            )
            archive.add_node(node)
            archive.record_lesson(
                node_id=node_id,
                kind="promoted" if merge_ok else "archived",
                surface=node.surface,
                variant_kind="MERGE",
                rationale=decision_reason,
                lesson=decision_reason,
                next_directive="Continue extending remaining failing tasks atop the merged harness.",
                improved=list(deltas_vs_primary["improved_tasks"]),
                regressed=list(deltas_vs_primary["regressed_tasks"]),
                max_entries=int(config["ltm_max_entries"]),
            )
            if status in ("completed", "archived"):
                runtime.retain_update(
                    attempt_id,
                    primary.snapshot_id,
                    cand_id,
                    decision_reason,
                )
            else:
                runtime.finish_attempt(
                    attempt_id,
                    "rejected_gate",
                    decision_reason,
                    parent=primary.snapshot_id,
                    candidate=cand_id,
                )
            return True
        except BudgetExhausted:
            runtime.fail(attempt_id, "Budget exhausted during recombination")
            raise


Orchestrator = DarwinXOrchestrator
