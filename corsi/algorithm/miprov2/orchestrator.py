# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MIPROv2 joint instruction and demonstration Bayesian optimization orchestrator.

Paper:
    Optimizing Instructions and Demonstrations for Multi-Stage Language Model Programs
    (Krista Opsahl-Ong et al., EMNLP 2024, arXiv:2406.11695)

Reference repository:
    URL: https://github.com/stanfordnlp/dspy
    Version: commit ``2c90703aae625a5513fa5b9ca78b4c6fe75c7d58``
    Core reference files:
        - ``dspy/teleprompt/mipro_optimizer_v2.py``
        - ``dspy/propose/grounded_proposer.py``
        - ``dspy/propose/dataset_summary_generator.py``
        - ``dspy/teleprompt/utils.py``
        - ``dspy/propose/utils.py``
"""

from __future__ import annotations

import copy
import json
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from corsi.algorithm.miprov2.config import (
    BOOTSTRAPPED_FEWSHOT_EXAMPLES_IN_CONTEXT,
    PLAN,
    is_zeroshot,
    normalize_config,
    prepare,
    resolve_search_dimensions,
)
from corsi.algorithm.miprov2.demos import (
    build_demo_candidate_sets,
    compose_prompt_with_demos,
    extract_bootstrap_demos,
    format_demo_list,
    strip_demo_block,
)
from corsi.algorithm.miprov2.prompt_templates import TIP_NAMES, TIPS
from corsi.algorithm.miprov2.tpe import CategoricalTPE
from corsi.contracts.models import DiagnoseInput, DiagnosisReport, FilterInput
from corsi.contracts.validation import InvalidEvaluationResult, InvalidOperatorOutput
from corsi.kernel.dispatch.worker import encode
from corsi.orchestration.context import runtime_seed
from corsi.substrate.metering.llm_meter import BudgetExhausted

__all__ = ["MIPROv2Orchestrator", "Orchestrator", "normalize_config", "prepare"]
configurable_operators = ("diagnose", "optimize", "filter")
fixed_operators = {}
RETIRES_ORCHESTRATOR_SEED = True

BOOTSTRAP_EVAL_ID = "miprov2:bootstrap:train"


@dataclass(frozen=True)
class _RunContext:
    runtime: Any
    config: dict[str, Any]
    root: str
    target_paths: tuple[str, ...]
    train_ids: tuple[str, ...]
    baseline_val: dict[str, Any]
    metric: str
    direction: str
    base_seed: int
    total_trials: int


def _combo_key(combo: Sequence[int]) -> str:
    return ",".join(str(int(v)) for v in combo)


def _parse_combo_key(key: str) -> tuple[int, ...]:
    return tuple(int(part) for part in key.split(","))


def _is_better(candidate_score: float, reference_score: float, direction: str) -> bool:
    return candidate_score > reference_score if direction == "maximize" else candidate_score < reference_score


def _metric_value(report: Mapping[str, Any], metric: str) -> float:
    metrics = report.get("metrics") or {}
    if metric not in metrics:
        raise InvalidEvaluationResult(f"MIPROv2 primary metric {metric!r} is missing from report")
    raw = metrics.get(metric)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise InvalidEvaluationResult(f"MIPROv2 primary metric {metric!r} is non-numeric")
    return float(raw)


def _metric_direction(report: Mapping[str, Any], metric: str) -> str:
    conditions = report.get("conditions")
    if isinstance(conditions, Mapping):
        metrics = conditions.get("metrics")
        if isinstance(metrics, Mapping):
            meta = metrics.get(metric)
            if isinstance(meta, Mapping) and meta.get("direction") in ("maximize", "minimize"):
                return str(meta.get("direction"))
    return "maximize"


def _resolve_editable_prompts(runtime, root: str) -> tuple[tuple[str, ...], dict[str, str]]:
    view = runtime.view(root)
    editable = tuple(path for path in sorted(view.files) if runtime.file_access(path) == "editable")
    if not editable:
        raise InvalidOperatorOutput("MIPROv2 Scope must resolve to at least one editable UTF-8 prompt file")
    seed_instructions: dict[str, str] = {}
    for path in editable:
        raw = view.files.get(path)
        if raw is None or b"\0" in raw:
            raise InvalidOperatorOutput(f"MIPROv2 editable prompt file must be valid UTF-8 text: {path}")
        try:
            decoded = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise InvalidOperatorOutput(f"MIPROv2 editable prompt file must be valid UTF-8: {path}") from exc
        cleaned = strip_demo_block(decoded)
        if not cleaned:
            raise InvalidOperatorOutput(f"MIPROv2 editable prompt file must be nonempty: {path}")
        seed_instructions[path] = cleaned
    return editable, seed_instructions


def _extract_diagnose_json(report: DiagnosisReport, expected_mode: str) -> dict[str, Any]:
    raw = getattr(report, "summary", None)
    if not isinstance(raw, str) or not raw.strip():
        raise InvalidOperatorOutput(f"MIPROv2 proposer returned empty summary for mode {expected_mode!r}")
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise InvalidOperatorOutput(f"Invalid MIPROv2 proposer JSON for {expected_mode!r}: {exc}") from None
    if not isinstance(parsed, dict) or parsed.get("schema") != PLAN or parsed.get("mode") != expected_mode:
        raise InvalidOperatorOutput(f"MIPROv2 proposer returned mismatched mode for {expected_mode!r}")
    return parsed


def _combo_content_signature(
    run_ctx: _RunContext,
    state: Mapping[str, Any],
    combo: Sequence[int],
) -> str:
    instruction_map = state.get("instruction_candidates") or {}
    demo_sets = state.get("demo_candidates") or [[]]
    rendered: dict[str, str] = {}
    for idx, path in enumerate(run_ctx.target_paths):
        inst_list = instruction_map.get(path) or [""]
        instruction_text = inst_list[int(combo[2 * idx])]
        demo_idx = int(combo[2 * idx + 1])
        demo_list = demo_sets[demo_idx] if demo_idx < len(demo_sets) else []
        rendered[path] = compose_prompt_with_demos(
            instruction_text,
            demo_list,
            header=run_ctx.config["demo_section_header"],
            max_chars=run_ctx.config["max_evidence_chars"],
        ).replace("\r\n", "\n").rstrip("\n")
    return json.dumps(rendered, ensure_ascii=False, sort_keys=True)


def _root_content_signature(
    run_ctx: _RunContext,
    seed_instructions: Mapping[str, str],
) -> str:
    rendered = {
        path: compose_prompt_with_demos(
            seed_instructions[path],
            (),
            header=run_ctx.config["demo_section_header"],
            max_chars=run_ctx.config["max_evidence_chars"],
        )
        .replace("\r\n", "\n")
        .rstrip("\n")
        for path in run_ctx.target_paths
    }
    return json.dumps(rendered, ensure_ascii=False, sort_keys=True)


def _propose_candidate_pool(
    run_ctx: _RunContext,
    seed_instructions: Mapping[str, str],
    dims: Mapping[str, int],
) -> dict[str, Any]:
    """Execute MIPROv2 Step 1 (demo bootstrapping) and Step 2 (grounded instruction proposal)."""
    runtime = run_ctx.runtime
    config = run_ctx.config
    init_rng = random.Random(run_ctx.base_seed)
    zeroshot = is_zeroshot(config)

    # Step 1: Bootstrap demo pool on Train split (strictly Train-only under S-05).
    pool_ids = list(run_ctx.train_ids)
    pool_cap = config.get("bootstrap_pool_size")
    if pool_cap is not None and pool_cap < len(pool_ids):
        init_rng.shuffle(pool_ids)
        pool_ids = pool_ids[:pool_cap]

    bootstrap_report = runtime.evaluate(
        BOOTSTRAP_EVAL_ID,
        run_ctx.root,
        "train",
        task_ids=tuple(pool_ids),
    )
    train_public_inputs = {task.task_id: task.public_input for task in runtime.tasks if task.split == "train"}
    boot_demos, labeled_demos = extract_bootstrap_demos(
        bootstrap_report,
        primary_metric=run_ctx.metric,
        direction=run_ctx.direction,
        metric_threshold=config.get("metric_threshold"),
        max_demo_chars=config["max_demo_chars"],
        task_inputs=train_public_inputs,
    )

    if zeroshot:
        # Mirror DSPy MIPROv2: bootstrap up to 3 in-context demos to ground instruction
        # proposal, then discard demo_candidates before Bayesian optimization.
        context_demos = boot_demos[:BOOTSTRAPPED_FEWSHOT_EXAMPLES_IN_CONTEXT]
        demo_sets: list[list[dict[str, Any]]] = [[]]
    else:
        demo_sets = build_demo_candidate_sets(
            boot_demos,
            labeled_demos,
            num_candidate_sets=dims["num_fewshot_candidates"],
            max_bootstrapped_demos=config["max_bootstrapped_demos"],
            max_labeled_demos=config["max_labeled_demos"],
            rng=init_rng,
        )
        context_demos = boot_demos[:BOOTSTRAPPED_FEWSHOT_EXAMPLES_IN_CONTEXT]

    # Step 2: Grounded Instruction Proposal under a managed control attempt anchored to root.
    control_attempt = "attempt-0"
    runtime.start(control_attempt, parent=run_ctx.root, control=True, round_number=0)
    diagnose_spec = runtime.operator_spec("diagnose")
    root_view = runtime.view(run_ctx.root)

    dataset_summary = ""
    if config["data_aware_proposer"]:
        ds_report = runtime.compute(
            f"{control_attempt}:dataset-summary",
            diagnose_spec,
            request=DiagnoseInput(
                parent=root_view,
                rollout=bootstrap_report,
                stage_notes={
                    "miprov2": {
                        "mode": "summarize_dataset",
                        "view_data_batch_size": config["view_data_batch_size"],
                        "max_summary_batches": config["max_summary_batches"],
                        "max_evidence_chars": config["max_evidence_chars"],
                    }
                },
            ),
            slot="diagnose",
            role="diagnose",
        )
        dataset_summary = str(_extract_diagnose_json(ds_report, "summarize_dataset").get("dataset_summary") or "")

    program_summary = ""
    if config["program_aware_proposer"]:
        sample_demos_text = format_demo_list(context_demos, max_chars=min(4000, config["max_evidence_chars"]))
        prog_report = runtime.compute(
            f"{control_attempt}:program-summary",
            diagnose_spec,
            request=DiagnoseInput(
                parent=root_view,
                rollout=bootstrap_report,
                stage_notes={
                    "miprov2": {
                        "mode": "describe_program",
                        "target_paths": list(run_ctx.target_paths),
                        "demos_text": sample_demos_text,
                    }
                },
            ),
            slot="diagnose",
            role="diagnose",
        )
        program_summary = str(_extract_diagnose_json(prog_report, "describe_program").get("program_summary") or "")

    instruction_candidates: dict[str, list[str]] = {}
    num_instruct = dims["num_instruct_candidates"]
    nonempty_demo_sets = [ds for ds in demo_sets if ds]

    for file_idx, path in enumerate(run_ctx.target_paths):
        seed_inst = seed_instructions[path]
        candidates = [seed_inst]
        for cand_idx in range(1, num_instruct):
            tip_name = init_rng.choice(TIP_NAMES) if config["tip_aware_proposer"] else "none"
            tip_text = TIPS.get(tip_name, "")
            if config["fewshot_aware_proposer"]:
                if nonempty_demo_sets:
                    chosen_demos = init_rng.choice(nonempty_demo_sets)
                else:
                    chosen_demos = context_demos
                demos_text = format_demo_list(chosen_demos, max_chars=min(6000, config["max_evidence_chars"]))
            else:
                demos_text = ""

            prop_report = runtime.compute(
                f"{control_attempt}:inst-f{file_idx}-c{cand_idx}",
                diagnose_spec,
                request=DiagnoseInput(
                    parent=root_view,
                    rollout=bootstrap_report,
                    stage_notes={
                        "miprov2": {
                            "mode": "propose_instruction",
                            "candidate_index": cand_idx,
                            "target_path": path,
                            "basic_instruction": seed_inst,
                            "dataset_summary": dataset_summary,
                            "program_summary": program_summary,
                            "task_demos_text": demos_text,
                            "tip_name": tip_name,
                            "tip_text": tip_text,
                            "prior_candidates": list(candidates),
                        }
                    },
                ),
                slot="diagnose",
                role="diagnose",
            )
            proposed = str(
                _extract_diagnose_json(prop_report, "propose_instruction").get("instruction") or seed_inst
            ).strip()
            candidates.append(proposed or seed_inst)
        instruction_candidates[path] = candidates

    runtime.finish_attempt(
        control_attempt,
        "no_change",
        "MIPROv2 Step 1-2 candidate pool proposal completed",
        parent=run_ctx.root,
    )

    cardinalities: list[int] = []
    for path in run_ctx.target_paths:
        cardinalities.append(len(instruction_candidates[path]))
        cardinalities.append(len(demo_sets))

    baseline_score = _metric_value(run_ctx.baseline_val, run_ctx.metric)
    tpe = CategoricalTPE(
        cardinalities,
        direction=run_ctx.direction,
        n_startup_trials=config["n_startup_trials"],
        gamma=config["tpe_gamma"],
        prior_weight=config["tpe_prior_weight"],
        multivariate=config["tpe_multivariate"],
    )
    baseline_combo = tuple(0 for _ in cardinalities)
    baseline_key = _combo_key(baseline_combo)
    tpe.tell(baseline_combo, baseline_score)

    root_sig = _root_content_signature(run_ctx, seed_instructions)

    return {
        "target_paths": list(run_ctx.target_paths),
        "dataset_summary": dataset_summary,
        "program_summary": program_summary,
        "instruction_candidates": instruction_candidates,
        "demo_candidates": demo_sets,
        "tpe": tpe.to_dict(),
        "combo_snapshots": {baseline_key: run_ctx.root},
        "content_snapshots": {root_sig: run_ctx.root},
        "combo_attempts": {},
        "minibatch_scores": {},
        "full_val_evals": {
            baseline_key: {
                "snapshot_id": run_ctx.root,
                "eval_id": "baseline",
                "score": baseline_score,
            }
        },
        "retained": [run_ctx.root],
        "eval_ids": ["baseline", BOOTSTRAP_EVAL_ID],
        "best_combo": baseline_key,
        "best_snapshot": run_ctx.root,
        "best_val_eval_id": "baseline",
        "best_val_score": baseline_score,
        "trials_completed": 0,
    }


def _build_compose_diagnosis(
    run_ctx: _RunContext,
    state: Mapping[str, Any],
    combo: Sequence[int],
) -> DiagnosisReport:
    instruction_map = state.get("instruction_candidates") or {}
    demo_sets = state.get("demo_candidates") or [[]]
    files_payload: dict[str, Any] = {}
    for idx, path in enumerate(run_ctx.target_paths):
        inst_idx = int(combo[2 * idx])
        demo_idx = int(combo[2 * idx + 1])
        inst_list = instruction_map.get(path) or [""]
        instruction_text = inst_list[inst_idx]
        demo_list = demo_sets[demo_idx] if demo_idx < len(demo_sets) else []
        files_payload[path] = {
            "instruction": instruction_text,
            "demos": demo_list,
            "header": run_ctx.config["demo_section_header"],
            "max_chars": run_ctx.config["max_evidence_chars"],
        }
    return DiagnosisReport(
        parent_snapshot_id=run_ctx.root,
        summary=json.dumps(
            {
                "schema": PLAN,
                "mode": "compose",
                "combo": list(combo),
                "files": files_payload,
            },
            ensure_ascii=False,
        ),
        plan=PLAN,
    )


def _record_full_val(
    state: dict[str, Any],
    combo_key: str,
    snapshot_id: str,
    eval_id: str,
    score: float,
    direction: str,
) -> None:
    state["full_val_evals"][combo_key] = {
        "snapshot_id": snapshot_id,
        "eval_id": eval_id,
        "score": float(score),
    }
    if eval_id not in state["eval_ids"]:
        state["eval_ids"].append(eval_id)
    if _is_better(score, float(state["best_val_score"]), direction):
        state["best_combo"] = combo_key
        state["best_snapshot"] = snapshot_id
        state["best_val_eval_id"] = eval_id
        state["best_val_score"] = float(score)


def _select_highest_avg_unevaluated_combo(state: Mapping[str, Any], direction: str) -> str | None:
    """Mirror DSPy ``get_program_with_highest_avg_score`` for periodic full validation."""
    full_evals = state.get("full_val_evals") or {}
    evaluated_snapshots = {
        entry.get("snapshot_id") for entry in full_evals.values() if isinstance(entry, Mapping)
    }
    snapshots = state.get("combo_snapshots") or {}
    minibatch_scores = state.get("minibatch_scores") or {}
    best_key: str | None = None
    best_avg: float | None = None
    for combo_key, score_list in minibatch_scores.items():
        snap_id = snapshots.get(combo_key)
        already_done = combo_key in full_evals or snap_id in evaluated_snapshots
        if already_done or not snap_id or not score_list:
            continue
        avg = sum(float(v) for v in score_list) / len(score_list)
        if best_avg is None or _is_better(avg, best_avg, direction):
            best_avg = avg
            best_key = combo_key
    return best_key


def _materialize_combo(
    run_ctx: _RunContext,
    state: dict[str, Any],
    attempt: str,
    combo: tuple[int, ...],
    combo_key: str,
) -> tuple[str | None, bool]:
    """Return ``(snapshot_id, created_new)`` for ``combo``; ``None`` if Filter rejected."""
    existing = state["combo_snapshots"].get(combo_key)
    if isinstance(existing, str) and existing:
        return existing, False

    content_sig = _combo_content_signature(run_ctx, state, combo)
    content_map = state.setdefault("content_snapshots", {})
    existing_by_content = content_map.get(content_sig)
    if isinstance(existing_by_content, str) and existing_by_content:
        state["combo_snapshots"][combo_key] = existing_by_content
        return existing_by_content, False

    runtime = run_ctx.runtime
    bootstrap_report = runtime.evaluation_report(BOOTSTRAP_EVAL_ID)
    compose_diagnosis = _build_compose_diagnosis(run_ctx, state, combo)
    new_snap, _receipt = runtime.edit(
        f"{attempt}:optimize",
        run_ctx.root,
        runtime.operator_spec("optimize"),
        request=compose_diagnosis,
        origin_parent_id=run_ctx.root,
        slot="optimize",
    )
    candidate_id = new_snap.snapshot_id
    diff_obj = runtime.state.diff(candidate_id, against=run_ctx.root)
    mutation = dict(snapshot_id=candidate_id, diff=encode(diff_obj.files))
    guard = runtime.compute(
        f"{attempt}:filter",
        runtime.operator_spec("filter"),
        request=FilterInput(
            parent=runtime.view(run_ctx.root),
            candidate=runtime.view(candidate_id),
            diff=diff_obj,
            rollout=bootstrap_report,
            comparison_snapshot_ids=tuple(state["retained"]),
        ),
        target_snapshot_id=candidate_id,
        slot="filter",
        role="filter",
    )
    if not guard.accepted:
        runtime.finish_attempt(
            attempt,
            "rejected_filter",
            guard.reason or "Rejected by Filter",
            parent=run_ctx.root,
            candidate=candidate_id,
        )
        return None, True

    runtime.record_candidate(attempt, run_ctx.root, mutation, run_ctx.baseline_val)
    runtime.retain_update(attempt, run_ctx.root, candidate_id, f"MIPROv2 candidate for combo {combo_key}")
    state["combo_snapshots"][combo_key] = candidate_id
    content_map[content_sig] = candidate_id
    state["combo_attempts"][combo_key] = attempt
    if candidate_id not in state["retained"]:
        state["retained"].append(candidate_id)
    return candidate_id, True


def _run_trial_round(
    run_ctx: _RunContext,
    state: dict[str, Any],
    round_idx: int,
) -> None:
    """Run one MIPROv2 Step 3 Bayesian optimization trial and optional periodic full Val."""
    runtime = run_ctx.runtime
    config = run_ctx.config
    attempt = f"attempt-{round_idx + 1}"
    trial_rng = random.Random(run_ctx.base_seed + (round_idx + 1) * 1009)
    tpe = CategoricalTPE.from_dict(state["tpe"])
    combo = tpe.suggest(trial_rng)
    combo_key = _combo_key(combo)

    runtime.start(attempt, parent=run_ctx.root, round_number=round_idx + 1)
    snapshot_id, created_new = _materialize_combo(run_ctx, state, attempt, combo, combo_key)

    if snapshot_id is None:
        tpe.reject(combo)
    else:
        if config["minibatch"]:
            batch_len = min(config["minibatch_size"], len(run_ctx.train_ids))
            batch_ids = tuple(trial_rng.sample(run_ctx.train_ids, batch_len))
            mb_eval_id = f"{attempt}:minibatch"
            mb_report = runtime.evaluate(
                mb_eval_id,
                snapshot_id,
                "train",
                attempt=attempt,
                task_ids=batch_ids,
            )
            mb_score = _metric_value(mb_report, run_ctx.metric)
            state["minibatch_scores"].setdefault(combo_key, []).append(mb_score)
            if mb_eval_id not in state["eval_ids"]:
                state["eval_ids"].append(mb_eval_id)
            tpe.tell(combo, mb_score)
            if not created_new:
                runtime.finish_attempt(
                    attempt,
                    "no_change",
                    f"Re-evaluated existing combo {combo_key} on Train minibatch",
                    parent=run_ctx.root,
                )
        else:
            cached = state["full_val_evals"].get(combo_key)
            if not isinstance(cached, Mapping):
                cached = next(
                    (
                        entry
                        for entry in state["full_val_evals"].values()
                        if isinstance(entry, Mapping) and entry.get("snapshot_id") == snapshot_id
                    ),
                    None,
                )
            if isinstance(cached, Mapping):
                state["full_val_evals"].setdefault(combo_key, dict(cached))
                tpe.tell(combo, float(cached["score"]))
            else:
                val_eval_id = f"{attempt}:val"
                val_report = runtime.evaluate(val_eval_id, snapshot_id, "val", attempt=attempt)
                val_score = _metric_value(val_report, run_ctx.metric)
                _record_full_val(state, combo_key, snapshot_id, val_eval_id, val_score, run_ctx.direction)
                tpe.tell(combo, val_score)
            if not created_new:
                runtime.finish_attempt(
                    attempt,
                    "no_change",
                    f"Re-used existing full Validation result for combo {combo_key}",
                    parent=run_ctx.root,
                )

    step_num = round_idx + 1
    periodic_due = (
        config["minibatch"]
        and (step_num % config["minibatch_full_eval_steps"] == 0 or step_num == run_ctx.total_trials)
    )
    if periodic_due and not runtime.stop_reason():
        candidate_key = _select_highest_avg_unevaluated_combo(state, run_ctx.direction)
        if candidate_key is not None:
            cand_snap = state["combo_snapshots"][candidate_key]
            orig_attempt = state["combo_attempts"].get(candidate_key)
            val_eval_id = f"miprov2:full-val:r{step_num}:{candidate_key}"
            val_report = runtime.evaluate(val_eval_id, cand_snap, "val", attempt=orig_attempt)
            val_score = _metric_value(val_report, run_ctx.metric)
            _record_full_val(state, candidate_key, cand_snap, val_eval_id, val_score, run_ctx.direction)
            # Feed full Validation observation back to TPE (matches DSPy mipro_optimizer_v2.py).
            tpe.tell(_parse_combo_key(candidate_key), val_score)

    state["tpe"] = tpe.to_dict()
    state["trials_completed"] = step_num


class MIPROv2Orchestrator:
    """Three-stage MIPROv2 Bayesian prompt & few-shot demonstration optimizer."""

    @staticmethod
    def run(ctx):
        runtime, root, config = ctx.runtime, ctx.root, dict(ctx.config)
        baseline_val = runtime.evaluate("baseline", root, "val")
        metric = runtime.config["primary_metric"]
        direction = _metric_direction(baseline_val, metric)
        target_paths, seed_instructions = _resolve_editable_prompts(runtime, root)
        train_ids = tuple(task.task_id for task in runtime.tasks if task.split == "train")
        if not train_ids:
            raise InvalidEvaluationResult("MIPROv2 requires a nonempty Train split")

        dims = resolve_search_dimensions(config, num_files=len(target_paths))
        if runtime.max_attempts == 0:
            runtime.promote(root, key="miprov2:promotion")
            return runtime.finish_selected("attempt_limit", [root], root, selected_evaluation="baseline")

        total_trials = (
            min(dims["num_trials"], runtime.max_attempts) if runtime.max_attempts > 0 else dims["num_trials"]
        )
        completion_reason = "attempt_limit" if total_trials < dims["num_trials"] else "max_trials"

        run_ctx = _RunContext(
            runtime=runtime,
            config=config,
            root=root,
            target_paths=target_paths,
            train_ids=train_ids,
            baseline_val=baseline_val,
            metric=metric,
            direction=direction,
            base_seed=runtime_seed(runtime, config),
            total_trials=total_trials,
        )

        start, imported_state = runtime.import_round("miprov2")
        if imported_state is not None:
            state = copy.deepcopy(imported_state)
        else:
            saved_init = runtime.load_record("miprov2:init:state")
            if saved_init is not None:
                state = copy.deepcopy(saved_init)
            else:
                try:
                    state = _propose_candidate_pool(run_ctx, seed_instructions, dims)
                except BudgetExhausted:
                    reason = runtime.stop_reason() or "budget_exhausted"
                    runtime.promote(root, key="miprov2:promotion")
                    return runtime.finish_selected(reason, [root], root, selected_evaluation="baseline")
                runtime.record("miprov2:init:state", state)

        reason = completion_reason
        for round_idx in runtime.rounds("miprov2", start, limit=total_trials):
            saved_round = runtime.load_record(f"miprov2:round:{round_idx}:state")
            if saved_round is not None:
                state = copy.deepcopy(saved_round)
                runtime.commit_round("miprov2", round_idx, state, list(state["retained"]), baseline="baseline")
                continue

            attempt = f"attempt-{round_idx + 1}"
            if runtime.stop_reason() and not runtime.started(attempt):
                reason = runtime.stop_reason()
                break

            try:
                _run_trial_round(run_ctx, state, round_idx)
            except BudgetExhausted:
                reason = runtime.stop_reason() or "budget_exhausted"
                break

            runtime.record(f"miprov2:round:{round_idx}:state", state)
            runtime.commit_round("miprov2", round_idx, state, list(state["retained"]), baseline="baseline")
            runtime.checkpoint("miprov2:trial-committed")
            if runtime.stop_reason():
                reason = runtime.stop_reason()
                break

        retained = list(dict.fromkeys(state.get("retained") or [root]))
        best_snapshot = str(state.get("best_snapshot") or root)
        best_val_eval_id = str(state.get("best_val_eval_id") or "baseline")
        if best_snapshot not in retained:
            retained.append(best_snapshot)

        runtime.promote(best_snapshot, key="miprov2:promotion")
        return runtime.finish_selected(
            reason,
            retained,
            best_snapshot,
            selected_evaluation=best_val_eval_id,
            miprov2_best_combo=state.get("best_combo"),
            miprov2_trials_completed=state.get("trials_completed", 0),
        )


Orchestrator = MIPROv2Orchestrator
