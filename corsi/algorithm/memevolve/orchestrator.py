# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MemEvolve meta-evolution orchestrator with 4-phase loop and two-stage multi-objective tournament.

Reference repository:
    https://github.com/bingreeky/MemEvolve
    commit: 6035d5659d7a092dbfa6a87b1a32a3cee652ba54
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from random import Random
from typing import Any

from corsi.algorithm.memevolve.config import (
    normalize_config,
    prepare,
    resolve_evolution_mode,
    validate_loop,
    validate_scope,
)
from corsi.algorithm.memevolve.policy import (
    MEMORY,
    POLICY,
    objective,
    rank,
    valid_memory,
    valid_policy,
)
from corsi.contracts.models import DiagnoseInput, EditTask, FilterInput
from corsi.kernel.dispatch.worker import encode
from corsi.kernel.evaluation.evaluator import operator_feedback
from corsi.orchestration.operator.shared.evidence import latest_public_task_evidence
from corsi.substrate.metering.llm_meter import BudgetExhausted

__all__ = [
    "MemEvolveOrchestrator",
    "Orchestrator",
    "RETIRES_ORCHESTRATOR_SEED",
    "configurable_operators",
    "normalize_config",
    "prepare",
    "validate_loop",
    "validate_scope",
]

RETIRES_ORCHESTRATOR_SEED = True
configurable_operators = ("diagnose", "optimize", "filter")


@dataclass(frozen=True)
class _RoundContext:
    runtime: Any
    config: Mapping[str, Any]
    mode: str
    metric: str
    direction: str
    baseline: Mapping[str, Any]
    public_inputs: Mapping[str, Any]


def _metric_direction(runtime: Any, metric: str) -> str:
    manifest = getattr(runtime, "dataset_manifest", None)
    if isinstance(manifest, Mapping):
        metrics = manifest.get("metrics")
        if isinstance(metrics, Mapping):
            meta = metrics.get(metric)
            if isinstance(meta, Mapping) and meta.get("direction") in ("maximize", "minimize"):
                return str(meta["direction"])
    return "maximize"


def _metric_score(report: Mapping[str, Any] | None, metric: str) -> float | None:
    if not report or not report.get("complete"):
        return None
    metrics = report.get("metrics")
    if not isinstance(metrics, Mapping):
        return None
    value = metrics.get(metric)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _is_better(candidate: float, reference: float, direction: str) -> bool:
    return candidate > reference if direction == "maximize" else candidate < reference


def _slot_creativity(base: float, slot: int, total: int) -> float:
    if total <= 1:
        return base
    span = 0.2
    offset = ((slot / (total - 1)) - 0.5) * span
    return max(0.0, min(1.0, base + offset))


def _rank_reports(
    reports: Mapping[str, Mapping[str, Any]],
    metric: str,
    config: Mapping[str, Any],
) -> list[str]:
    objectives: dict[str, tuple[float, int, float]] = {}
    for key, report in reports.items():
        value = objective(report, metric)
        if value is not None:
            objectives[key] = value
    return rank(
        objectives,
        selection_mode=str(config["selection_mode"]),
        pareto_weights=config["pareto_weights"],
    )


def _has_operator(runtime: Any, name: str) -> bool:
    return runtime.operator_spec(name) is not None


def _run_round(
    rctx: _RoundContext,
    index: int,
    state: dict[str, Any],
    batch: Sequence[str],
    final_batch: Sequence[str],
) -> dict[str, Any] | None:
    runtime = rctx.runtime
    config = rctx.config
    parent = str(state["current"])
    prefix = f"memevolve:{index}"
    source = runtime.evaluate(f"{prefix}:feedback", parent, "train", task_ids=batch)
    if not source.get("complete"):
        return None

    public = {task_id: rctx.public_inputs[task_id] for task_id in batch if task_id in rctx.public_inputs}
    train_evidence = latest_public_task_evidence(operator_feedback(source).get("items"), public)
    existing_systems = list(state.get("existing_systems") or ())
    snapshots: dict[str, str] = {"parent": parent}
    smoke_reports: dict[str, Mapping[str, Any]] = {}
    shared_diagnosis: Any = None
    candidates_count = int(config["candidates"])
    smoke_size = int(config["smoke_eval_size"])
    has_diagnose = _has_operator(runtime, "diagnose")
    has_filter = _has_operator(runtime, "filter")

    for slot in range(candidates_count):
        attempt = f"attempt-{index * candidates_count + slot}"
        runtime.start(attempt, parent=parent, evolution_round=index)
        creativity = _slot_creativity(float(config["creativity_index"]), slot, candidates_count)
        stage_inputs = {
            "mode": rctx.mode,
            "slot": slot,
            "train": train_evidence,
            "creativity_index": creativity,
            "existing_systems": list(existing_systems),
            "clear_storage_per_round": bool(config["clear_storage_per_round"]),
            "max_fix_attempts": int(config["max_fix_attempts"]),
            "max_evidence_chars": int(config["max_evidence_chars"]),
            "max_trace_chars": int(config["max_trace_chars"]),
            "max_memory_entries": int(config["max_memory_entries"]),
            "rail_path": str(config["rail_path"]),
            "store_path": str(config["store_path"]),
            "agent_config_path": str(config["agent_config_path"]),
        }

        diagnosis = None
        if has_diagnose:
            if config["per_candidate_analysis"] or shared_diagnosis is None:
                diagnosis = runtime.compute(
                    f"{attempt}:diagnose",
                    runtime.operator_spec("diagnose"),
                    request=DiagnoseInput(
                        parent=runtime.view(parent),
                        rollout=source,
                        stage_notes=stage_inputs,
                    ),
                    slot="diagnose",
                    role="diagnose",
                )
                if not config["per_candidate_analysis"]:
                    shared_diagnosis = diagnosis
            else:
                diagnosis = shared_diagnosis

        focus_paths = (
            (MEMORY, POLICY)
            if rctx.mode == "declarative"
            else (str(config["rail_path"]), str(config["store_path"]), str(config["agent_config_path"]))
        )
        edit_request = EditTask(
            focus_paths=focus_paths,
            instruction=str(diagnosis.summary) if diagnosis is not None else "",
            stage_notes=stage_inputs,
        )
        new_snap, receipt = runtime.edit(
            f"{attempt}:optimize",
            parent,
            runtime.operator_spec("optimize"),
            request=edit_request,
            origin_parent_id=parent,
            slot="optimize",
        )
        proposal_info = runtime.artifact(f"{attempt}:optimize", "proposal", required=False) or {}
        proposed_name = str(proposal_info.get("system_name") or "").strip()
        if proposed_name and proposed_name not in existing_systems:
            existing_systems.append(proposed_name)

        candidate = new_snap.snapshot_id
        unchanged = candidate == parent and not receipt.tool_artifacts
        if unchanged or candidate in snapshots.values():
            reason = str(proposal_info.get("reason") or "No distinct valid memory architecture")
            runtime.finish_attempt(attempt, "no_change", reason, parent=parent, require_parent_evaluation=False)
            continue

        diff_obj = runtime.state.diff(candidate, against=parent)
        mutation = dict(snapshot_id=candidate, diff=encode(diff_obj.files))
        runtime.record_candidate(
            attempt,
            parent,
            mutation,
            source,
            reference_evaluations=[source.get("evaluation_id")],
        )
        if has_filter:
            decision = runtime.compute(
                f"{attempt}:filter",
                runtime.operator_spec("filter"),
                request=FilterInput(
                    parent=runtime.view(parent),
                    candidate=runtime.view(candidate),
                    diff=diff_obj,
                    rollout=source,
                ),
                target_snapshot_id=candidate,
                slot="filter",
                role="filter",
            )
            if not decision.accepted:
                runtime.finish_attempt(attempt, "rejected_filter", decision.reason, parent=parent, candidate=candidate)
                continue

        if smoke_size > 0:
            smoke_tasks = tuple(batch[:smoke_size])
            smoke = runtime.evaluate(f"{prefix}:smoke:{attempt}", candidate, "train", attempt, smoke_tasks)
            smoke_reports[attempt] = smoke
            if objective(smoke, rctx.metric) is None:
                runtime.finish_attempt(
                    attempt,
                    "failed",
                    "Candidate failed Train smoke validation",
                    candidate=candidate,
                )
                continue

        snapshots[attempt] = candidate

    def evaluate_stage(stage: str, keys: Sequence[str], tasks: Sequence[str]) -> dict[str, Mapping[str, Any]]:
        return {
            key: runtime.evaluate(
                f"{prefix}:{stage}:{key}",
                snapshots[key],
                "train",
                None if key == "parent" else key,
                tasks,
            )
            for key in keys
        }

    initial = evaluate_stage("initial", list(snapshots), batch)
    shortlist = _rank_reports(initial, rctx.metric, config)[: int(config["finalists"])]
    final = evaluate_stage("final", shortlist, final_batch) if shortlist else {}
    order = _rank_reports(final, rctx.metric, config)
    winner = next(iter(order), "parent")

    winner_val_report: Mapping[str, Any] | None = None
    winner_snapshot = snapshots.get(winner)
    if winner != "parent" and winner_snapshot is not None and config["validate_on_val"]:
        winner_val_report = runtime.evaluate(f"{prefix}:val:{winner}", winner_snapshot, "val", winner)

    for attempt, candidate in snapshots.items():
        if attempt == "parent":
            continue
        first = initial.get(attempt)
        last = final.get(attempt)
        first_bad = objective(first, rctx.metric) is None
        last_bad = last is not None and objective(last, rctx.metric) is None
        if first_bad or last_bad:
            runtime.finish_attempt(
                attempt,
                "failed",
                "Incomplete score or Target accounting",
                candidate=candidate,
            )
            continue
        probes = [first, last] if last is not None else [first]
        if attempt in smoke_reports:
            probes.insert(0, smoke_reports[attempt])
        if attempt == winner and winner_val_report is not None:
            probes.append(winner_val_report)
        runtime.commit_candidate_decision(
            attempt,
            candidate_id=candidate,
            status="promoted" if attempt == winner else "rejected",
            reason="MemEvolve tournament winner" if attempt == winner else "Eliminated in MemEvolve tournament",
            candidate_evaluations=[report.get("evaluation_id") for report in probes if report],
            reference_evaluations=[source.get("evaluation_id")],
        )

    next_state = dict(state)
    next_state["existing_systems"] = existing_systems
    history = list(state.get("round_history") or ())
    history.append(
        {
            "round": index,
            "winner": winner,
            "shortlist": list(shortlist),
            "candidates_admitted": len(snapshots) - 1,
        }
    )
    next_state["round_history"] = history

    if winner != "parent" and winner_snapshot is not None:
        winner_eval_id = (final.get(winner) or {}).get("evaluation_id")
        next_state["current"] = winner_snapshot
        next_state["selection"] = [winner, winner_eval_id]
        if winner_val_report is not None:
            val_score = _metric_score(winner_val_report, rctx.metric)
            best_val = next_state.get("best_val_score")
            if val_score is not None and (best_val is None or _is_better(val_score, float(best_val), rctx.direction)):
                next_state["best_val"] = winner_snapshot
                next_state["best_val_attempt"] = winner
                next_state["best_val_score"] = val_score
                next_state["best_val_eval_id"] = winner_val_report.get("evaluation_id")
    return next_state


class MemEvolveOrchestrator:
    """Bi-level MemEvolve orchestrator supporting LiteAgent Memory Rail and declarative modes."""

    @staticmethod
    def run(ctx):
        runtime, config, root = ctx.runtime, dict(ctx.config), ctx.root
        files = runtime.view(root).files
        mode = resolve_evolution_mode(config, files=files)
        if mode == "declarative":
            if not valid_memory(json.loads(files.get(MEMORY, b"null"))) or not valid_policy(
                json.loads(files.get(POLICY, b"null"))
            ):
                raise ValueError("MemEvolve declarative mode requires valid initial memory and retrieval files")

        baseline = runtime.evaluate("baseline", root, "val")
        if not baseline.get("complete"):
            return runtime.finish_selected(runtime.stop_reason() or "baseline_failed", [], None)

        metric = str(runtime.config.get("primary_metric") or "")
        direction = _metric_direction(runtime, metric)
        baseline_score = _metric_score(baseline, metric)
        start, imported = runtime.import_round("memevolve")
        state = imported or {
            "current": root,
            "selection": None,
            "best_val": root if config["validate_on_val"] else None,
            "best_val_attempt": None,
            "best_val_score": baseline_score if config["validate_on_val"] else None,
            "best_val_eval_id": baseline.get("evaluation_id") if config["validate_on_val"] else None,
            "existing_systems": [],
            "round_history": [],
        }

        train_tasks = [task for task in runtime.tasks if task.split == "train"]
        task_ids = [task.task_id for task in train_tasks]
        public_inputs = {task.task_id: task.public_input for task in train_tasks}
        rctx = _RoundContext(
            runtime=runtime,
            config=config,
            mode=mode,
            metric=metric,
            direction=direction,
            baseline=baseline,
            public_inputs=public_inputs,
        )

        run_seed = config["seed"] if config.get("seed") is not None else runtime.run_seed
        size = int(config["batch_size"])
        candidates = int(config["candidates"])
        limit = min(int(config["rounds"]), len(task_ids) // (2 * size), runtime.max_attempts // candidates)
        reason = "stream_finished"
        for index in runtime.rounds("memevolve", start, divisor=candidates, limit=limit):
            if index >= limit:
                break
            round_key = f"memevolve:round:{index}:state"
            saved = runtime.load_record(round_key)
            if saved is not None:
                state = dict(saved)
                continue
            if runtime.stop_reason():
                reason = runtime.stop_reason()
                break
            offset = 2 * size * index
            batch_end = offset + size
            final_end = offset + 2 * size
            batch = task_ids[offset:batch_end]
            sampled = Random(int(run_seed) + index).sample(batch, int(config["resample"]))
            final_batch = sampled + task_ids[batch_end:final_end]
            try:
                outcome = _run_round(rctx, index, state, batch, final_batch)
                if outcome is None:
                    reason = runtime.stop_reason() or "incomplete_train"
                    break
                state = outcome
                retained = [state["current"]]
                if state.get("best_val") and state["best_val"] not in retained:
                    retained.append(state["best_val"])
                runtime.commit_round("memevolve", index, state, retained)
                runtime.record(round_key, state)
            except BudgetExhausted as exc:
                reason = runtime.stop_reason() or str(exc)
                break
            if runtime.stop_reason():
                reason = runtime.stop_reason()
                break

        if config["validate_on_val"]:
            best_attempt = state.get("best_val_attempt")
            if best_attempt:
                return runtime.finish_candidate_search(
                    reason,
                    retained_attempts=[best_attempt],
                    selected_attempt=best_attempt,
                    evaluation_id=state.get("best_val_eval_id"),
                )
            return runtime.finish_selected(
                reason,
                [root],
                root,
                selected_evaluation=baseline.get("evaluation_id"),
            )
        if state.get("selection"):
            attempt, evaluation = state["selection"]
            return runtime.finish_candidate_search(
                reason,
                retained_attempts=[attempt],
                selected_attempt=attempt,
                evaluation_id=evaluation,
            )
        return runtime.finish_selected(reason, [root], root, selected_evaluation=baseline.get("evaluation_id"))


Orchestrator = MemEvolveOrchestrator
