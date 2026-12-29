# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Harness^2 Orchestrator: Two-level recursive agent harnessing (task-level & harnessing-level).

Paper:
    HARNESS^2: Recursive Agent Harnessing for an Open World
    (Ruiyao Xu et al., 2026, arXiv:2610.14224v1)

Reference repository:
    URL: https://github.com/google-research/harness2
    Version: branch ``main`` (commit ``6868817``)
    Core reference files:
        - ``harness2/core/recursion.py``
        - ``harness2/core/schedule.py``
        - ``harness2/core/selection.py``
        - ``harness2/core/library.py``
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from statistics import mean
from typing import Any

from corsi.algorithm.harness2.config import normalize_config, prepare, validate_loop
from corsi.algorithm.harness2.library_store import (
    add_library_entry,
    all_state_snapshots,
    build_task_stream,
    create_initial_state,
    has_valid_experience,
    library_inventory_summary,
    render_library_context,
    snapshot_inventory_from_bytes,
)
from corsi.algorithm.harness2.sessions import (
    editable_paths,
    evaluate_validation_candidate,
    metric_info,
    run_blind_selection,
    run_edit_stage_batch,
    run_experience_reflection,
    run_rollout_batch,
    snapshot_raw_files,
    snapshot_text_files,
)
from corsi.algorithm.harness2.surface import build_unified_diff, find_grader_verdict_violation, tree_diversity
from corsi.orchestration.context import runtime_max_attempts, runtime_seed
from corsi.substrate.metering.llm_meter import BudgetExhausted

__all__ = [
    "Harness2Orchestrator",
    "Orchestrator",
    "normalize_config",
    "prepare",
    "validate_loop",
]

configurable_operators = ("diagnose", "optimize", "filter")
ALLOW_EXTENDED_READONLY_ROLES = True
required_training_splits = frozenset({"train"})
RETIRES_ORCHESTRATOR_SEED = True

BASELINE_VAL_KEY = "baseline"


def _build_pool_entry(stage: Mapping[str, Any], rollout_rec: Mapping[str, Any] | None) -> dict[str, Any]:
    return {
        "label": str(stage.get("label") or ""),
        "dim": str(stage.get("dim") or ""),
        "parent_label": str(stage.get("parent_label") or "base"),
        "snapshot_id": str(stage.get("snapshot_id") or ""),
        "kept_base": bool(stage.get("kept_base", False)),
        "fell_back": bool(stage.get("fell_back", False)),
        "error": str(stage.get("error") or ""),
        "notes": str(stage.get("notes") or ""),
        "diff": str(stage.get("diff") or ""),
        "rollout": dict((rollout_rec or {}).get("view") or {}),
    }


def _rebaseline_pool(
    runtime: Any,
    pool_entries: Sequence[Mapping[str, Any]],
    *,
    baseline_files: Mapping[str, str],
    baseline_label: str,
    max_diff_chars: int,
) -> list[dict[str, Any]]:
    """Recompute every pool entry's diff relative to ``baseline_files``."""
    out: list[dict[str, Any]] = []
    for entry in pool_entries:
        copied = dict(entry)
        snap_id = str(entry.get("snapshot_id") or "")
        label = str(entry.get("label") or "candidate")
        if snap_id and not entry.get("fell_back"):
            cand_files = snapshot_text_files(runtime, snap_id)
            copied["parent_label"] = baseline_label
            copied["diff"] = build_unified_diff(
                baseline_files,
                cand_files,
                from_label=baseline_label,
                to_label=label,
                max_chars=max_diff_chars,
            )
        out.append(copied)
    return out


def _editable_files_map(runtime: Any, snapshot_id: str) -> dict[str, str]:
    files = snapshot_text_files(runtime, snapshot_id)
    return {rel: body for rel, body in sorted(files.items()) if runtime.file_access(rel) == "editable"}


def _run_parallel_task(
    runtime: Any,
    *,
    step: int,
    task_id: str,
    task_prompt: str,
    task_public_input: Any,
    root: str,
    base_records: Sequence[dict[str, Any]],
    library_text: str,
    has_library: bool,
    config: Mapping[str, Any],
    state: dict[str, Any],
    metric: str,
) -> dict[str, Any]:
    """Execute parallel task-level recursion (2k proposals -> 2k probes -> k compositions -> k finals)."""
    k = int(config.get("k", 1))
    propose_workers = int(config.get("propose_workers", 1))
    rollout_workers = int(config.get("rollout_workers", 1))
    scoping = bool(config.get("enable_scoping", True))
    compose_enabled = bool(config.get("enable_composition", True))

    base_views = [rec.get("view") or {} for rec in base_records]
    base_eval_ids = [
        str(rec.get("eval_id") or "")
        for rec in base_records
        if rec.get("report") is not None and rec.get("eval_id")
    ]
    primary_base = next((rec for rec in base_records if rec.get("report") is not None), base_records[0])
    base_report = primary_base.get("report") or {}
    base_eval_id = str(primary_base.get("eval_id") or "") or None

    propose_specs: list[dict[str, Any]] = []
    for idx in range(1, k + 1):
        dims = ("INV", "DOM") if scoping else ("GENERIC_A", "GENERIC_B")
        for dim in dims:
            if scoping:
                label = f"{dim.lower()}{idx}"
                prompt_dim = dim
            else:
                suffix = "a" if dim.endswith("A") else "b"
                label = f"cand{idx}{suffix}"
                prompt_dim = "GENERIC"
            propose_specs.append(
                {
                    "label": label,
                    "dim": prompt_dim,
                    "parent_label": "base",
                    "attempt_prefix": f"attempt-{step}-{label}",
                    "parent_snapshot_id": root,
                    "session": {
                        "mode": "propose",
                        "dim": prompt_dim,
                        "k": k,
                        "index": idx,
                        "round_t": None,
                        "task_id": task_id,
                        "task_prompt": task_prompt,
                        "base_rollouts": base_views,
                        "library_context": library_text,
                        "has_library": has_library,
                        "domain_word": config.get("domain_word", "domain"),
                        "deliverable_word": config.get("deliverable_word", "deliverable"),
                        "work_description": config.get("work_description", ""),
                        "max_evidence_chars": int(config.get("max_evidence_chars", 24000)),
                    },
                }
            )

    propose_stages = run_edit_stage_batch(
        runtime,
        propose_specs,
        config=config,
        base_report=base_report,
        base_eval_id=base_eval_id,
        reference_eval_ids=base_eval_ids,
        workers=propose_workers,
    )

    probe_items = [
        {
            "label": str(stage.get("label") or ""),
            "eval_key": f"t{step}:probe:{stage.get('label')}",
            "snapshot_id": str(stage.get("snapshot_id") or root),
            "attempt_id": stage.get("attempt_id"),
        }
        for stage in propose_stages
    ]
    probe_rollouts = run_rollout_batch(
        runtime,
        probe_items,
        task_id=task_id,
        task_public_input=task_public_input,
        config=config,
        state=state,
        metric=metric,
        workers=rollout_workers,
    )

    all_stages: list[dict[str, Any]] = list(propose_stages)
    all_rollouts: dict[str, dict[str, Any]] = {
        **{str(rec.get("label") or ""): rec for rec in base_records},
        **probe_rollouts,
    }
    pool_entries = [
        _build_pool_entry(stage, probe_rollouts.get(str(stage.get("label") or ""))) for stage in propose_stages
    ]

    if not compose_enabled:
        final_labels = [str(stage.get("label") or "") for stage in propose_stages]
        trees = {
            str(stage.get("label") or ""): snapshot_text_files(runtime, str(stage.get("snapshot_id") or root))
            for stage in propose_stages
        }
        return {
            "stages": all_stages,
            "rollouts": all_rollouts,
            "pool_entries": pool_entries,
            "final_labels": final_labels,
            "snapshot_by_label": {str(st.get("label") or ""): str(st.get("snapshot_id") or root) for st in all_stages},
            "diversity": tree_diversity(trees),
        }

    probe_eval_ids = list(base_eval_ids)
    for stage in propose_stages:
        rec = probe_rollouts.get(str(stage.get("label") or "")) or {}
        if rec.get("report") is not None and rec.get("eval_id"):
            probe_eval_ids.append(str(rec.get("eval_id")))
    compose_specs: list[dict[str, Any]] = []
    for idx in range(1, k + 1):
        label = f"agg{idx}"
        compose_specs.append(
            {
                "label": label,
                "dim": "AGG",
                "parent_label": "base",
                "attempt_prefix": f"attempt-{step}-{label}",
                "parent_snapshot_id": root,
                "session": {
                    "mode": "compose",
                    "recursion_mode": "parallel",
                    "k": k,
                    "index": idx,
                    "round_t": None,
                    "task_id": task_id,
                    "task_prompt": task_prompt,
                    "base_rollouts": base_views,
                    "pool": pool_entries,
                    "library_context": library_text,
                    "has_library": has_library,
                    "domain_word": config.get("domain_word", "domain"),
                    "deliverable_word": config.get("deliverable_word", "deliverable"),
                    "work_description": config.get("work_description", ""),
                    "max_evidence_chars": int(config.get("max_evidence_chars", 24000)),
                },
            }
        )

    compose_stages = run_edit_stage_batch(
        runtime,
        compose_specs,
        config=config,
        base_report=base_report,
        base_eval_id=base_eval_id,
        reference_eval_ids=probe_eval_ids,
        workers=propose_workers,
    )
    final_items = [
        {
            "label": str(stage.get("label") or ""),
            "eval_key": f"t{step}:final:{stage.get('label')}",
            "snapshot_id": str(stage.get("snapshot_id") or root),
            "attempt_id": stage.get("attempt_id"),
        }
        for stage in compose_stages
    ]
    final_rollouts = run_rollout_batch(
        runtime,
        final_items,
        task_id=task_id,
        task_public_input=task_public_input,
        config=config,
        state=state,
        metric=metric,
        workers=rollout_workers,
    )

    all_stages.extend(compose_stages)
    all_rollouts.update(final_rollouts)
    full_pool = [
        *pool_entries,
        *(_build_pool_entry(stage, final_rollouts.get(str(stage.get("label") or ""))) for stage in compose_stages),
    ]
    final_labels = [str(stage.get("label") or "") for stage in compose_stages]
    final_trees = {
        str(stage.get("label") or ""): snapshot_text_files(runtime, str(stage.get("snapshot_id") or root))
        for stage in compose_stages
    }
    return {
        "stages": all_stages,
        "rollouts": all_rollouts,
        "pool_entries": full_pool,
        "final_labels": final_labels,
        "snapshot_by_label": {str(st.get("label") or ""): str(st.get("snapshot_id") or root) for st in all_stages},
        "diversity": tree_diversity(final_trees),
    }


def _run_sequential_task(
    runtime: Any,
    *,
    step: int,
    task_id: str,
    task_prompt: str,
    task_public_input: Any,
    root: str,
    base_records: Sequence[dict[str, Any]],
    library_text: str,
    has_library: bool,
    config: Mapping[str, Any],
    state: dict[str, Any],
    metric: str,
) -> dict[str, Any]:
    """Execute sequential task-level recursion (k chained contrastive Propose-Probe-Compose rounds)."""
    k = int(config.get("k", 1))
    propose_workers = min(2, int(config.get("propose_workers", 1)))
    rollout_workers = int(config.get("rollout_workers", 1))
    scoping = bool(config.get("enable_scoping", True))
    compose_enabled = bool(config.get("enable_composition", True))

    base_views = [rec.get("view") or {} for rec in base_records]
    base_eval_ids = [
        str(rec.get("eval_id") or "")
        for rec in base_records
        if rec.get("report") is not None and rec.get("eval_id")
    ]
    primary_base = next((rec for rec in base_records if rec.get("report") is not None), base_records[0])
    base_report = primary_base.get("report") or {}
    base_eval_id = str(primary_base.get("eval_id") or "") or None

    current_snap = root
    current_report = base_report
    current_eval_id = base_eval_id
    history_entries: list[dict[str, Any]] = []
    checkpoint_snaps: list[tuple[str, str]] = []
    all_stages: list[dict[str, Any]] = []
    all_rollouts: dict[str, dict[str, Any]] = {str(rec.get("label") or ""): rec for rec in base_records}
    final_labels: list[str] = []
    max_diff_chars = int(config.get("max_diff_chars", 4000))

    for round_t in range(1, k + 1):
        parent_label = "base" if round_t == 1 else f"c{round_t - 1}"
        dims = ("INV", "DOM") if scoping else ("GENERIC_A", "GENERIC_B")
        propose_specs: list[dict[str, Any]] = []
        for dim in dims:
            if scoping:
                label = f"{dim.lower()}{round_t}"
                prompt_dim = dim
            else:
                suffix = "a" if dim.endswith("A") else "b"
                label = f"cand{round_t}{suffix}"
                prompt_dim = "GENERIC"
            propose_specs.append(
                {
                    "label": label,
                    "dim": prompt_dim,
                    "parent_label": parent_label,
                    "attempt_prefix": f"attempt-{step}-{label}",
                    "parent_snapshot_id": current_snap,
                    "session": {
                        "mode": "propose",
                        "dim": prompt_dim,
                        "k": k,
                        "index": round_t,
                        "round_t": round_t if k > 1 else None,
                        "task_id": task_id,
                        "task_prompt": task_prompt,
                        "base_rollouts": base_views,
                        "history_pool": list(history_entries),
                        "library_context": library_text,
                        "has_library": has_library,
                        "domain_word": config.get("domain_word", "domain"),
                        "deliverable_word": config.get("deliverable_word", "deliverable"),
                        "work_description": config.get("work_description", ""),
                        "max_evidence_chars": int(config.get("max_evidence_chars", 24000)),
                    },
                }
            )

        propose_ref_evals = list(base_eval_ids)
        if current_eval_id and current_eval_id not in propose_ref_evals:
            propose_ref_evals.append(current_eval_id)
        round_stages = run_edit_stage_batch(
            runtime,
            propose_specs,
            config=config,
            base_report=current_report,
            base_eval_id=current_eval_id,
            reference_eval_ids=propose_ref_evals,
            workers=propose_workers,
        )
        probe_items = [
            {
                "label": str(stage.get("label") or ""),
                "eval_key": f"t{step}:probe:{stage.get('label')}",
                "snapshot_id": str(stage.get("snapshot_id") or current_snap),
                "attempt_id": stage.get("attempt_id"),
            }
            for stage in round_stages
        ]
        probe_rollouts = run_rollout_batch(
            runtime,
            probe_items,
            task_id=task_id,
            task_public_input=task_public_input,
            config=config,
            state=state,
            metric=metric,
            workers=rollout_workers,
        )
        all_stages.extend(round_stages)
        all_rollouts.update(probe_rollouts)

        round_pool = [
            *history_entries,
            *(_build_pool_entry(stage, probe_rollouts.get(str(stage.get("label") or ""))) for stage in round_stages),
        ]

        if not compose_enabled:
            round_labels = [str(stage.get("label") or "") for stage in round_stages]
            history_entries = round_pool
            final_labels.extend(round_labels)
            if round_t < k:
                mid_sel = run_blind_selection(
                    runtime,
                    step=step,
                    task_id=task_id,
                    task_prompt=task_prompt,
                    recursion_mode="sequential",
                    k=k,
                    final_labels=round_labels,
                    rollouts=all_rollouts,
                    config=config,
                    anchor_snapshot=root,
                    anchor_report=base_report,
                    anchor_eval_id=base_eval_id,
                    suffix=f"-r{round_t}",
                )
                chosen_mid = str(mid_sel.get("chosen_label") or round_labels[0])
                chosen_stage = next((st for st in round_stages if st.get("label") == chosen_mid), round_stages[0])
                current_snap = str(chosen_stage.get("snapshot_id") or current_snap)
                chosen_rec = probe_rollouts.get(chosen_mid) or {}
                if chosen_rec.get("report") is not None:
                    current_report = chosen_rec.get("report") or base_report
                    current_eval_id = str(chosen_rec.get("eval_id") or "") or base_eval_id
            continue

        ck = f"c{round_t}"
        current_files = snapshot_text_files(runtime, current_snap)
        compose_pool = _rebaseline_pool(
            runtime,
            round_pool,
            baseline_files=current_files,
            baseline_label=parent_label,
            max_diff_chars=max_diff_chars,
        )
        prior_ckpts = [
            {"label": ck_lbl, "files": _editable_files_map(runtime, ck_snap)}
            for ck_lbl, ck_snap in checkpoint_snaps
        ]
        comp_spec = {
            "label": ck,
            "dim": "COMPOSE",
            "parent_label": parent_label,
            "attempt_prefix": f"attempt-{step}-{ck}",
            "parent_snapshot_id": current_snap,
            "session": {
                "mode": "compose",
                "recursion_mode": "sequential",
                "k": k,
                "index": round_t,
                "round_t": round_t if k > 1 else None,
                "task_id": task_id,
                "task_prompt": task_prompt,
                "base_rollouts": base_views,
                "pool": compose_pool,
                "checkpoint_snapshots": prior_ckpts,
                "library_context": library_text,
                "has_library": has_library,
                "domain_word": config.get("domain_word", "domain"),
                "deliverable_word": config.get("deliverable_word", "deliverable"),
                "work_description": config.get("work_description", ""),
                "max_evidence_chars": int(config.get("max_evidence_chars", 24000)),
            },
        }
        comp_eval_refs = list(propose_ref_evals)
        for st in round_stages:
            rec = probe_rollouts.get(str(st.get("label") or "")) or {}
            if rec.get("report") is not None and rec.get("eval_id"):
                comp_eval_refs.append(str(rec.get("eval_id")))
        comp_stage = run_edit_stage_batch(
            runtime,
            [comp_spec],
            config=config,
            base_report=current_report,
            base_eval_id=current_eval_id,
            reference_eval_ids=comp_eval_refs,
            workers=1,
        )[0]
        comp_roll = run_rollout_batch(
            runtime,
            [
                {
                    "label": ck,
                    "eval_key": f"t{step}:final:{ck}",
                    "snapshot_id": str(comp_stage.get("snapshot_id") or current_snap),
                    "attempt_id": comp_stage.get("attempt_id"),
                }
            ],
            task_id=task_id,
            task_public_input=task_public_input,
            config=config,
            state=state,
            metric=metric,
            workers=1,
        )
        all_stages.append(comp_stage)
        all_rollouts.update(comp_roll)
        comp_rec = comp_roll.get(ck) or {}
        history_entries = [*round_pool, _build_pool_entry(comp_stage, comp_rec)]
        comp_snap = str(comp_stage.get("snapshot_id") or current_snap)
        if comp_rec.get("report") is not None:
            current_snap = comp_snap
            checkpoint_snaps.append((ck, current_snap))
            current_report = comp_rec.get("report") or current_report
            current_eval_id = str(comp_rec.get("eval_id") or "") or current_eval_id
        final_labels.append(ck)

    return {
        "stages": all_stages,
        "rollouts": all_rollouts,
        "pool_entries": history_entries,
        "final_labels": final_labels,
        "snapshot_by_label": {str(st.get("label") or ""): str(st.get("snapshot_id") or root) for st in all_stages},
        "diversity": None,
    }


def _consolidate_library_snapshot(
    runtime: Any,
    *,
    step: int,
    root: str,
    state: dict[str, Any],
    config: Mapping[str, Any],
    anchor_report: Mapping[str, Any],
    anchor_eval_id: str | None,
    metric: str,
    direction: str,
    offline: bool,
) -> None:
    """Synthesize a single deployment harness from all accumulated domain library entries."""
    libraries = state.get("libraries") or {}
    all_entries: list[Mapping[str, Any]] = []
    for domain in sorted(libraries):
        all_entries.extend(libraries.get(domain) or ())
    if not all_entries or runtime.stop_reason() is not None:
        return

    lib_text = render_library_context(
        all_entries,
        domain="all-domains",
        snapshot_reader=lambda sid: snapshot_raw_files(runtime, sid),
        base_files=snapshot_text_files(runtime, root),
        path_filter=lambda rel: runtime.file_access(rel) == "editable",
        max_entries=int(config.get("max_library_entries_in_prompt", 5)),
        max_chars=max(2000, int(config.get("max_evidence_chars", 24000)) // 2),
    )
    cons_spec = {
        "label": "library_consolidated",
        "dim": "CONSOLIDATE",
        "parent_label": "base",
        "attempt_prefix": f"attempt-{step}-consolidate-n{len(all_entries)}",
        "parent_snapshot_id": root,
        "session": {
            "mode": "consolidate",
            "library_context": lib_text,
            "domain_word": config.get("domain_word", "domain"),
            "work_description": config.get("work_description", ""),
            "max_evidence_chars": int(config.get("max_evidence_chars", 24000)),
        },
    }
    stage = run_edit_stage_batch(
        runtime,
        [cons_spec],
        config=config,
        base_report=anchor_report,
        base_eval_id=anchor_eval_id,
        reference_eval_ids=[anchor_eval_id] if anchor_eval_id else [],
        workers=1,
    )[0]
    cons_snap = str(stage.get("snapshot_id") or "")
    if cons_snap and cons_snap != root and not stage.get("fell_back"):
        state["consolidated_snapshot_id"] = cons_snap
        if offline:
            evaluate_validation_candidate(
                runtime,
                state,
                eval_key=f"harness2:val:t{step}:consolidate-n{len(all_entries)}",
                snapshot_id=cons_snap,
                metric=metric,
                direction=direction,
            )


def _finalize_run(
    runtime: Any,
    config: Mapping[str, Any],
    state: Mapping[str, Any],
    *,
    reason: str,
) -> dict[str, Any]:
    offline = config.get("mode") == "offline"
    if offline:
        selected = str(state.get("best_snapshot_id") or state.get("root_snapshot_id") or "")
        selected_eval = state.get("best_val_eval_id")
    else:
        selected = str(
            state.get("consolidated_snapshot_id")
            or state.get("last_adopted_snapshot_id")
            or state.get("root_snapshot_id")
            or ""
        )
        selected_eval = None

    runtime.promote(selected, key="harness2:promotion")
    base_scores = list(state.get("online_base_scores") or ())
    adopted_scores = list(state.get("online_adopted_scores") or ())
    extra = {
        "harness2_mode": config.get("mode"),
        "recursion_mode": config.get("recursion_mode"),
        "k": int(config.get("k", 1)),
        "completed_tasks": int(state.get("completed_tasks", 0)),
        "library_entries": library_inventory_summary(state),
        "online_base_score": round(mean(base_scores), 6) if base_scores else None,
        "online_adopted_score": round(mean(adopted_scores), 6) if adopted_scores else None,
    }
    return runtime.finish_selected(
        reason,
        [selected],
        selected,
        selected_evaluation=selected_eval,
        **extra,
    )


class Harness2Orchestrator:
    """Two-level recursive agent harnessing orchestrator (task-level & harnessing-level)."""

    @staticmethod
    def run(ctx: Any) -> dict[str, Any]:
        runtime = ctx.runtime
        config = normalize_config(dict(ctx.config))
        root = ctx.root
        offline = config.get("mode") == "offline"
        run_seed = runtime_seed(runtime, config)

        train_tasks = [task for task in runtime.tasks if task.split == "train"]
        if not train_tasks:
            raise ValueError("Harness2 requires nonempty Train tasks")
        task_map = {str(task.task_id): task for task in train_tasks}

        baseline_val_score: float | None = None
        baseline_val_eval_id: str | None = None
        metric = str(config.get("primary_metric") or runtime.config.get("primary_metric") or "score")
        direction = "maximize"

        if offline:
            if not any(task.split == "val" for task in runtime.tasks):
                raise ValueError("Offline Harness2 requires nonempty Validation tasks")
            baseline = runtime.evaluate(BASELINE_VAL_KEY, root, "val")
            if not baseline.get("complete"):
                return runtime.finish_selected(runtime.stop_reason() or "baseline_failed", [], None)
            metric, direction = metric_info(runtime, config, baseline)
            baseline_val_eval_id = str(baseline.get("evaluation_id") or BASELINE_VAL_KEY)
            raw_val = (baseline.get("metrics") or {}).get(metric)
            baseline_val_score = float(raw_val) if isinstance(raw_val, (int, float)) else None

        state = create_initial_state(
            root_snapshot_id=root,
            baseline_val_score=baseline_val_score,
            baseline_val_eval_id=baseline_val_eval_id,
            mode=str(config.get("mode") or "offline"),
        )

        start_round, saved_state = runtime.import_round("harness2")
        if isinstance(saved_state, Mapping) and saved_state.get("root_snapshot_id"):
            state = dict(saved_state)
            state["mode"] = str(config.get("mode") or "offline")
            if offline and baseline_val_eval_id is not None:
                validated = dict(state.get("validated_snapshots") or {})
                validated.setdefault(root, {"eval_id": baseline_val_eval_id, "score": baseline_val_score})
                state["validated_snapshots"] = validated
                eval_ids = list(state.get("eval_ids") or ())
                if baseline_val_eval_id not in eval_ids:
                    eval_ids.insert(0, baseline_val_eval_id)
                state["eval_ids"] = eval_ids
                if state.get("best_val_score") is None and baseline_val_score is not None:
                    state["best_snapshot_id"] = root
                    state["best_val_score"] = baseline_val_score
                    state["best_val_eval_id"] = baseline_val_eval_id
            start_idx = int(state.get("completed_tasks", start_round))
        else:
            start_idx = 0

        if getattr(runtime, "max_attempts", None) == 0:
            return _finalize_run(runtime, config, state, reason="evaluation_only")
        cap = runtime_max_attempts(runtime)

        per_domain_cap = int(config.get("max_tasks", 4)) if bool(config.get("per_domain_max_tasks", False)) else None
        stream = build_task_stream(
            train_tasks,
            domain_field=config.get("domain_field"),
            seed=run_seed,
            shuffle=bool(config.get("shuffle", True)),
            max_tasks_per_domain=per_domain_cap,
        )
        max_tasks = len(stream) if per_domain_cap is not None else min(len(stream), int(config.get("max_tasks", 4)))
        run_limit = max_tasks if cap is None else min(max_tasks, start_idx + int(cap))

        reason = "stream_finished"
        k = int(config.get("k", 1))
        rollout_workers = int(config.get("rollout_workers", 1))
        recursion_mode = str(config.get("recursion_mode") or "parallel")
        enable_library = bool(config.get("enable_library", True))
        eval_every = int(config.get("eval_every", 1))
        last_base_report: dict[str, Any] | None = None
        last_base_eval_id: str | None = None

        for step in range(start_idx, run_limit):
            if hasattr(runtime, "begin_round"):
                runtime.begin_round("harness2", step)
            stop = runtime.stop_reason()
            if stop is not None:
                reason = stop
                break

            domain, task_id = stream[step]
            task_obj = task_map.get(task_id)
            task_public_input = getattr(task_obj, "public_input", None) if task_obj is not None else None

            try:
                base_items = [
                    {
                        "label": f"base{i}",
                        "eval_key": f"t{step}:base{i}",
                        "snapshot_id": root,
                        "attempt_id": None,
                    }
                    for i in range(1, k + 1)
                ]
                base_map = run_rollout_batch(
                    runtime,
                    base_items,
                    task_id=task_id,
                    task_public_input=task_public_input,
                    config=config,
                    state=state,
                    metric=metric,
                    workers=rollout_workers,
                )
                base_records = [base_map.get(f"base{i}", {}) for i in range(1, k + 1)]
                primary_base = next((rec for rec in base_records if rec.get("report") is not None), None)
                if primary_base is not None:
                    if not offline:
                        metric, direction = metric_info(runtime, config, primary_base.get("report") or {})
                    last_base_report = primary_base.get("report")
                    last_base_eval_id = str(primary_base.get("eval_id") or "") or None

                if primary_base is None or not any((rec.get("view") or {}).get("ok") for rec in base_records):
                    state.setdefault("task_records", []).append(
                        {"step": step, "domain": domain, "task_id": task_id, "status": "base_failed"}
                    )
                    state["completed_tasks"] = step + 1
                    runtime.commit_round("harness2", step, state, all_state_snapshots(state))
                    continue

                task_prompt = str((primary_base.get("view") or {}).get("task_prompt") or "")
                domain_entries = list((state.get("libraries") or {}).get(domain) or ()) if enable_library else []
                has_library = bool(domain_entries)
                library_text = (
                    render_library_context(
                        domain_entries,
                        domain=domain,
                        snapshot_reader=lambda sid: snapshot_raw_files(runtime, sid),
                        base_files=snapshot_text_files(runtime, root),
                        path_filter=lambda rel: runtime.file_access(rel) == "editable",
                        max_entries=int(config.get("max_library_entries_in_prompt", 5)),
                        max_chars=max(2000, int(config.get("max_evidence_chars", 24000)) // 3),
                    )
                    if has_library
                    else ""
                )

                runner = _run_parallel_task if recursion_mode == "parallel" else _run_sequential_task
                mode_out = runner(
                    runtime,
                    step=step,
                    task_id=task_id,
                    task_prompt=task_prompt,
                    task_public_input=task_public_input,
                    root=root,
                    base_records=base_records,
                    library_text=library_text,
                    has_library=has_library,
                    config=config,
                    state=state,
                    metric=metric,
                )

                sel = run_blind_selection(
                    runtime,
                    step=step,
                    task_id=task_id,
                    task_prompt=task_prompt,
                    recursion_mode=recursion_mode,
                    k=k,
                    final_labels=mode_out.get("final_labels") or (),
                    rollouts=mode_out.get("rollouts") or {},
                    config=config,
                    anchor_snapshot=root,
                    anchor_report=primary_base.get("report") or {},
                    anchor_eval_id=last_base_eval_id,
                )

                sel_ok = bool(sel.get("ok"))
                chosen_label = str(sel.get("chosen_label") or "") if sel_ok else ""
                snapshot_by_label = mode_out.get("snapshot_by_label") or {}
                adopted_snap = str(snapshot_by_label.get(chosen_label) or root) if (sel_ok and chosen_label) else root
                if sel_ok and chosen_label:
                    state["last_adopted_snapshot_id"] = adopted_snap

                base_step_scores = [
                    float(rec.get("telemetry_score"))
                    for rec in base_records
                    if isinstance(rec.get("telemetry_score"), (int, float))
                ]
                adopted_roll = (mode_out.get("rollouts") or {}).get(chosen_label) or {} if sel_ok else {}
                adopted_score = adopted_roll.get("telemetry_score")
                if base_step_scores and isinstance(adopted_score, (int, float)):
                    state.setdefault("online_base_scores", []).append(mean(base_step_scores))
                    state.setdefault("online_adopted_scores", []).append(float(adopted_score))

                library_added = False
                if enable_library and sel_ok:
                    base_files = snapshot_text_files(runtime, root)
                    adopted_files = snapshot_text_files(runtime, adopted_snap)
                    reflect_pool = _rebaseline_pool(
                        runtime,
                        mode_out.get("pool_entries") or (),
                        baseline_files=base_files,
                        baseline_label="base",
                        max_diff_chars=int(config.get("max_diff_chars", 4000)),
                    )
                    experience = run_experience_reflection(
                        runtime,
                        step=step,
                        task_id=task_id,
                        task_prompt=task_prompt,
                        selection_result=sel,
                        base_rollout_views=[rec.get("view") or {} for rec in base_records],
                        pool_entries=reflect_pool,
                        config=config,
                        anchor_snapshot=root,
                        anchor_report=primary_base.get("report") or {},
                        anchor_eval_id=last_base_eval_id,
                        base_harness_files=base_files,
                        adopted_harness_files=adopted_files,
                        editable_file_paths=editable_paths(runtime, root),
                    )
                    tree_clean = not (
                        bool(config.get("forbid_grader_verdicts", True))
                        and find_grader_verdict_violation(adopted_files)
                    )
                    if has_valid_experience(experience) and tree_clean:
                        inv = snapshot_inventory_from_bytes(snapshot_raw_files(runtime, adopted_snap))
                        library_added = add_library_entry(
                            state,
                            domain,
                            task_id=task_id,
                            snapshot_id=adopted_snap,
                            label=chosen_label,
                            why=str(sel.get("why") or ""),
                            experience=experience,
                            inventory=inv,
                        )

                due_for_val = offline and eval_every > 0 and (step + 1) % eval_every == 0
                if due_for_val and sel_ok and adopted_snap != root:
                    evaluate_validation_candidate(
                        runtime,
                        state,
                        eval_key=f"harness2:val:t{step}:{chosen_label}",
                        snapshot_id=adopted_snap,
                        metric=metric,
                        direction=direction,
                    )

                state.setdefault("task_records", []).append(
                    {
                        "step": step,
                        "domain": domain,
                        "task_id": task_id,
                        "status": "ok" if sel.get("ok") else "partial",
                        "chosen_label": chosen_label,
                        "adopted_snapshot_id": adopted_snap,
                        "trivial_selection": bool(sel.get("trivial", False)),
                        "selection_fallback": bool(sel.get("fallback", False)),
                        "library_added": library_added,
                        "diversity": mode_out.get("diversity"),
                    }
                )
                state["completed_tasks"] = step + 1

                should_consolidate = (
                    (step + 1) >= run_limit
                    and enable_library
                    and bool(config.get("consolidate_library", True))
                )
                consolidate_stop: str | None = None
                if should_consolidate and last_base_report is not None and runtime.stop_reason() is None:
                    try:
                        _consolidate_library_snapshot(
                            runtime,
                            step=step,
                            root=root,
                            state=state,
                            config=config,
                            anchor_report=last_base_report,
                            anchor_eval_id=last_base_eval_id,
                            metric=metric,
                            direction=direction,
                            offline=offline,
                        )
                    except BudgetExhausted as exc:
                        consolidate_stop = str(exc)

                runtime.commit_round("harness2", step, state, all_state_snapshots(state))
                if consolidate_stop is not None:
                    reason = consolidate_stop
                    break
            except BudgetExhausted as exc:
                reason = str(exc)
                break

        if reason == "stream_finished":
            reached_cap = (
                cap is not None
                and (int(state.get("completed_tasks", 0)) - start_idx) >= int(cap)
                and run_limit < max_tasks
            )
            if runtime.stop_reason() == "deadline":
                reason = "deadline"
            elif reached_cap:
                reason = "attempt_limit"

        return _finalize_run(runtime, config, state, reason=reason)


Orchestrator = Harness2Orchestrator
