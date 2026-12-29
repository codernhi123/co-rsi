# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""EvoPrompt evolutionary discrete prompt optimization orchestrator (GA and DE).

Paper:
    Connecting Large Language Models with Evolutionary Algorithms Yields Powerful Prompt Optimizers
    (Qingyan Guo et al., ICLR 2024, arXiv:2309.08532v3)

Reference repository:
    URL: https://github.com/beeevita/EvoPrompt
    Version: commit ``94caff336555df99acc5c338c7930c40cc550ad9`` (``main``)
    Core reference files:
        - ``evoluter.py``
        - ``evolution.py``
        - ``args.py``
        - ``utils.py``
        - ``llm_client.py``
        - ``data/template_de.py``
        - ``data/template_ga.py``
        - ``BBH/evoluter.py``
"""

from __future__ import annotations

import copy
import random
from dataclasses import dataclass

from corsi.algorithm.evoprompt.config import normalize_config, prepare, validate_loop
from corsi.contracts.models import EditTask, FilterInput
from corsi.contracts.validation import InvalidEvaluationResult, InvalidOperatorOutput
from corsi.kernel.batching import FAILURES
from corsi.kernel.dispatch.worker import encode
from corsi.orchestration.context import runtime_seed
from corsi.substrate.metering.llm_meter import BudgetExhausted

__all__ = ["EvoPromptOrchestrator", "Orchestrator", "normalize_config", "prepare", "validate_loop"]
configurable_operators = ("optimize", "filter")
fixed_operators = {}
RETIRES_ORCHESTRATOR_SEED = True

INIT_ROOT_EVAL = "evoprompt:init:root:train"


def _normalize_prompt(prompt_text: str) -> str:
    return prompt_text.replace("\r\n", "\n").strip()


def _is_better(score_a: float, score_b: float, direction: str) -> bool:
    return score_a > score_b if direction == "maximize" else score_a < score_b


def _metric_value(report: dict, metric: str) -> float:
    metrics = report.get("metrics") or {}
    if metric not in metrics:
        raise InvalidEvaluationResult(f"EvoPrompt primary metric {metric!r} is missing from report")
    return float(metrics.get(metric))


def _resolve_target_prompt(runtime, root: str) -> tuple[str, str]:
    view = runtime.view(root)
    editable = tuple(path for path in sorted(view.files) if runtime.file_access(path) == "editable")
    if len(editable) != 1:
        raise InvalidOperatorOutput("EvoPrompt Scope must resolve to exactly one editable UTF-8 prompt file")
    target_path = editable[0]
    raw = view.files.get(target_path)
    if raw is None:
        raise InvalidOperatorOutput(f"EvoPrompt editable prompt file is missing: {target_path}")
    try:
        prompt_text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InvalidOperatorOutput(f"EvoPrompt prompt file must be valid UTF-8: {target_path}") from exc
    if not prompt_text.strip() or "\0" in prompt_text:
        raise InvalidOperatorOutput(f"EvoPrompt prompt file must be nonempty UTF-8 without NUL: {target_path}")
    return target_path, prompt_text.strip()


def _read_prompt(runtime, snapshot_id: str, target_path: str) -> str:
    view = runtime.view(snapshot_id)
    editable = {path for path in view.files if runtime.file_access(path) == "editable"}
    if editable != {target_path}:
        raise InvalidOperatorOutput("EvoPrompt candidate modified its editable file set")
    raw = view.files.get(target_path)
    if raw is None:
        raise InvalidOperatorOutput(f"EvoPrompt candidate removed target prompt file: {target_path}")
    try:
        prompt_text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InvalidOperatorOutput("EvoPrompt candidate prompt must be valid UTF-8") from exc
    if not prompt_text.strip() or "\0" in prompt_text:
        raise InvalidOperatorOutput("EvoPrompt candidate prompt must be nonempty UTF-8 without NUL")
    return prompt_text.strip()


def _resolve_demo_domain(config: dict) -> str:
    domain = config["demo_domain"]
    if domain != "auto":
        return domain
    return "sim" if config["evo_mode"] == "de" else "cls"


def _roulette_weights(scores: list[float], direction: str) -> list[float]:
    if not scores:
        return []
    if direction == "maximize":
        if all(value >= 0.0 for value in scores) and sum(scores) > 0.0:
            return list(scores)
        lowest = min(scores)
        shifted = [value - lowest for value in scores]
        return shifted if sum(shifted) > 0.0 else [1.0] * len(scores)
    highest = max(scores)
    inverted = [highest - value for value in scores]
    return inverted if sum(inverted) > 0.0 else [1.0] * len(scores)


def _select_k_init(initial_mode: str, ranked_ids: list[str], k: int, rng: random.Random) -> list[str]:
    if not ranked_ids:
        return []
    half = max(1, k // 2)
    if initial_mode == "topk":
        return list(ranked_ids[:k])
    if initial_mode == "bottomk":
        start = max(0, len(ranked_ids) - k)
        return list(ranked_ids[start:])
    if initial_mode == "randomk":
        return rng.sample(ranked_ids, min(k, len(ranked_ids)))
    if initial_mode == "para_topk":
        return list(ranked_ids[:half])
    if initial_mode == "para_bottomk":
        start = max(0, len(ranked_ids) - half)
        return list(ranked_ids[start:])
    return rng.sample(ranked_ids, min(half, len(ranked_ids)))


def _rank_ids(ids: list[str], registry: dict[str, dict], direction: str) -> list[str]:
    reverse = direction == "maximize"
    indexed = list(enumerate(ids))
    indexed.sort(
        key=lambda pair: (
            registry.get(pair[1], {}).get("score", 0.0),
            -pair[0] if reverse else pair[0],
        ),
        reverse=reverse,
    )
    return [sid for _, sid in indexed]


def _is_retained(state: dict, snapshot_id: str | None) -> bool:
    if not snapshot_id:
        return False
    entry = state.get("registry", {}).get(snapshot_id)
    if entry is None:
        return False
    return bool(entry.get("retained", True))


def _best_in_population(population: list[str], registry: dict[str, dict], direction: str, fallback: str) -> str:
    candidates = [sid for sid in population if sid in registry and registry.get(sid, {}).get("retained", True)]
    if not candidates:
        return fallback
    best_id = candidates[0]
    best_score = registry.get(best_id, {}).get("score")
    for sid in candidates[1:]:
        score = registry.get(sid, {}).get("score")
        if score is None:
            continue
        if best_score is None or _is_better(score, best_score, direction):
            best_id = sid
            best_score = score
    return best_id


def _run_parallel_settled(runtime, jobs: list[tuple[str, dict]], max_workers: int, submitter):
    """Run managed submissions with bounded concurrency, collecting per-job business failures."""
    if not jobs:
        return {}, {}
    limit = max(1, max_workers)
    queue = list(jobs)
    in_flight = {}
    results = {}
    errors = {}
    try:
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
                if isinstance(outcome.error, FAILURES):
                    errors[job_id] = outcome.error
                    continue
                raise outcome.error
            results[job_id] = outcome.value
    except BaseException:
        cancel = getattr(runtime, "cancel", None)
        if callable(cancel):
            for handle in list(in_flight):
                cancel(handle)
        while in_flight:
            finished = runtime.wait_any(set(in_flight))
            in_flight.pop(finished, None)
            finished.result()
        raise
    return results, errors


def _get_evaluation_report(runtime, eval_id: str) -> dict | None:
    try:
        return runtime.evaluation_report(eval_id)
    except InvalidEvaluationResult:
        return None


def _filter_provenance(runtime, registry: dict[str, dict], edit_base: str, source_ids: tuple[str, ...]):
    additional: list[str] = []
    seen_attempts: set[str] = set()
    ref_evals: list[str] = []
    seen_evals: set[str] = set()

    for sid in (edit_base, *source_ids):
        entry = registry.get(sid)
        if entry is None:
            continue
        eval_id = entry.get("eval_id")
        if eval_id and eval_id not in seen_evals and _get_evaluation_report(runtime, eval_id) is not None:
            seen_evals.add(eval_id)
            ref_evals.append(eval_id)
        if sid == edit_base:
            continue
        src_attempt = entry.get("attempt_id")
        if src_attempt and src_attempt not in seen_attempts and runtime.started(src_attempt):
            seen_attempts.add(src_attempt)
            additional.append(src_attempt)
    return additional, ref_evals


def _register_entry(
    state: dict,
    *,
    snapshot_id: str,
    eval_id: str,
    prompt_text: str,
    score: float,
    mark: str,
    attempt_id: str | None,
    retained: bool = False,
) -> dict:
    existing = state["registry"].get(snapshot_id)
    is_retained = bool(retained or (existing is not None and existing.get("retained", False)))
    entry = dict(
        snapshot_id=snapshot_id,
        eval_id=eval_id,
        prompt=prompt_text,
        score=score,
        mark=mark,
        attempt_id=attempt_id,
        retained=is_retained,
    )
    state["registry"][snapshot_id] = entry
    if is_retained:
        norm = _normalize_prompt(prompt_text)
        if norm not in state["prompt_to_sid"]:
            state["prompt_to_sid"][norm] = snapshot_id
    return entry


def _make_optimize_request(job: dict) -> tuple[EditTask, dict]:
    payload = job["payload"]
    stage_notes: dict = {"operation": payload["operation"]}
    for key in ("prompt", "prompt0", "prompt1", "prompt2", "prompt3"):
        if key in payload:
            stage_notes[key] = payload[key]
    config_override: dict = {}
    for key in ("template", "demo_domain", "max_generation_retries"):
        if key in payload:
            config_override[key] = payload[key]
    task = EditTask(
        focus_paths=(payload["target_path"],),
        instruction=job["summary"],
        stage_notes=stage_notes,
    )
    return task, config_override


def _execute_optimize_phase(runtime, baseline_val: dict, pending_jobs: list[dict], max_workers: int):
    del baseline_val
    workers = min(max_workers, max(1, len(pending_jobs)))
    if workers <= 1:
        results = {}
        errors = {}
        for job in pending_jobs:
            attempt = job["attempt"]
            task, config_override = _make_optimize_request(job)
            try:
                results[attempt] = runtime.edit(
                    f"{attempt}:optimize",
                    job["edit_base"],
                    runtime.operator_spec("optimize"),
                    request=task,
                    config_override=config_override or None,
                    origin_parent_id=job["edit_base"],
                    slot="optimize",
                )
            except FAILURES as exc:
                errors[attempt] = exc
        return results, errors

    def _submit(attempt: str, job: dict):
        task, config_override = _make_optimize_request(job)
        return runtime.submit_edit(
            f"{attempt}:optimize",
            job["edit_base"],
            runtime.operator_spec("optimize"),
            request=task,
            config_override=config_override or None,
            origin_parent_id=job["edit_base"],
            slot="optimize",
        )

    return _run_parallel_settled(
        runtime,
        [(job["attempt"], job) for job in pending_jobs],
        workers,
        _submit,
    )


def _execute_eval_phase(runtime, to_evaluate: list[dict], train_ids: tuple[str, ...], max_workers: int):
    workers = min(max_workers, max(1, len(to_evaluate)))
    if workers <= 1 or len(to_evaluate) == 1:
        results = {}
        errors = {}
        for item in to_evaluate:
            attempt = item["attempt"]
            eval_id = f"{attempt}:candidate-train"
            try:
                results[attempt] = runtime.evaluate(
                    eval_id,
                    item["snapshot_id"],
                    "train",
                    attempt=attempt,
                    task_ids=train_ids,
                )
            except FAILURES as exc:
                errors[attempt] = exc
        return results, errors
    return _run_parallel_settled(
        runtime,
        [(item["attempt"], item) for item in to_evaluate],
        workers,
        lambda attempt, item: runtime.submit_evaluation(
            f"{attempt}:candidate-train",
            item["snapshot_id"],
            "train",
            attempt=attempt,
            task_ids=train_ids,
        ),
    )


def _restore_completed_job(runtime, state: dict, job: dict, metric: str) -> dict | None:
    attempt = job["attempt"]
    target_path = job["payload"]["target_path"]
    saved = runtime.load_record(f"evoprompt:job:{attempt}")
    if saved is not None:
        restored = dict(saved)
        sid = restored.get("snapshot_id")
        if restored.get("status") == "evaluated" and sid:
            terminal = runtime.terminal(attempt)
            if terminal is not None:
                is_retained = terminal.get("status") == "updated"
            else:
                is_retained = bool(restored.get("admitted", False))
            if sid not in state["registry"]:
                prompt_text = restored.get("prompt") or _read_prompt(runtime, sid, target_path)
                _register_entry(
                    state,
                    snapshot_id=sid,
                    eval_id=restored["eval_id"],
                    prompt_text=prompt_text,
                    score=float(restored["score"]),
                    mark=str(restored.get("mark") or job["mark"]),
                    attempt_id=attempt,
                    retained=is_retained,
                )
            elif is_retained:
                entry = state["registry"].get(sid)
                if entry is not None:
                    entry["retained"] = True
                    norm = _normalize_prompt(entry.get("prompt", ""))
                    if norm and norm not in state["prompt_to_sid"]:
                        state["prompt_to_sid"][norm] = sid
        return restored
    terminal = runtime.terminal(attempt)
    if terminal is None:
        return None
    status = terminal.get("status")
    if status == "no_change":
        return dict(status="no_change", snapshot_id=None, attempt=attempt, edit_base=job["edit_base"])
    if status == "rejected_filter":
        cand_id = (terminal.get("candidate") or {}).get("snapshot_id")
        resolved = None
        if cand_id and terminal.get("reason") == "duplicate_instruction":
            norm = _normalize_prompt(_read_prompt(runtime, cand_id, target_path))
            candidate_sid = state["prompt_to_sid"].get(norm)
            if _is_retained(state, candidate_sid):
                resolved = candidate_sid
        return dict(
            status="duplicate" if resolved else "rejected_filter",
            snapshot_id=resolved,
            attempt=attempt,
            edit_base=job["edit_base"],
        )
    if status in ("updated", "rejected_gate"):
        cand_id = (terminal.get("candidate") or {}).get("snapshot_id")
        is_retained = status == "updated"
        if cand_id:
            if cand_id not in state["registry"]:
                eval_id = f"{attempt}:candidate-train"
                report = _get_evaluation_report(runtime, eval_id)
                if report is None or not report.get("complete"):
                    return dict(status="failed", snapshot_id=None, attempt=attempt, edit_base=job["edit_base"])
                prompt_text = _read_prompt(runtime, cand_id, target_path)
                _register_entry(
                    state,
                    snapshot_id=cand_id,
                    eval_id=eval_id,
                    prompt_text=prompt_text,
                    score=_metric_value(report, metric),
                    mark=job["mark"],
                    attempt_id=attempt,
                    retained=is_retained,
                )
            entry = state["registry"].get(cand_id)
            if is_retained and entry is not None:
                entry["retained"] = True
                norm = _normalize_prompt(entry.get("prompt", ""))
                if norm and norm not in state["prompt_to_sid"]:
                    state["prompt_to_sid"][norm] = cand_id
            return dict(
                status="evaluated",
                snapshot_id=cand_id,
                attempt=attempt,
                edit_base=job["edit_base"],
                eval_id=entry["eval_id"],
                score=entry["score"],
                prompt=entry["prompt"],
                mark=entry["mark"],
                decided=True,
                admitted=is_retained,
            )
    return dict(status="failed", snapshot_id=None, attempt=attempt, edit_base=job["edit_base"])


def _screen_mutations(
    runtime,
    config: dict,
    state: dict,
    baseline_val: dict,
    baseline_train: dict,
    pending_jobs: list[dict],
    opt_results: dict,
    opt_errors: dict,
    target_path: str,
):
    outcomes: dict[str, dict] = {}
    to_evaluate: list[dict] = []
    pending_duplicates: dict[str, str] = {}
    comparison_sids = [sid for sid, entry in state["registry"].items() if entry.get("retained", True)]
    in_batch_norms: dict[str, str] = {}

    for job in pending_jobs:
        attempt = job["attempt"]
        edit_base = job["edit_base"]
        if attempt in opt_errors:
            runtime.fail(attempt, str(opt_errors.get(attempt)))
            outcomes[attempt] = dict(status="failed", snapshot_id=None, attempt=attempt, edit_base=edit_base)
            continue
        edit_result = opt_results.get(attempt)
        if edit_result is None:
            snapshot_id = None
        else:
            new_snap, _receipt = edit_result
            snapshot_id = new_snap.snapshot_id if new_snap.snapshot_id != edit_base else None
        if snapshot_id is None:
            runtime.finish_attempt(attempt, "no_change", "No prompt change produced", parent=edit_base)
            outcomes[attempt] = dict(status="no_change", snapshot_id=None, attempt=attempt, edit_base=edit_base)
            continue

        try:
            prompt_text = _read_prompt(runtime, snapshot_id, target_path)
            additional_sources, ref_evals = _filter_provenance(
                runtime, state["registry"], edit_base, job["source_ids"]
            )
            diff_obj = runtime.state.diff(snapshot_id, against=edit_base)
            mutation = dict(snapshot_id=snapshot_id, diff=encode(diff_obj.files))
            runtime.record_candidate(
                attempt,
                edit_base,
                mutation,
                baseline_train,
                additional_sources=additional_sources,
                reference_evaluations=ref_evals,
            )
            refs = tuple(comparison_sids) if config["deduplicate_population"] else ()
            check = runtime.compute(
                f"{attempt}:filter",
                runtime.operator_spec("filter"),
                request=FilterInput(
                    parent=runtime.view(edit_base),
                    candidate=runtime.view(snapshot_id),
                    diff=diff_obj,
                    rollout=baseline_train,
                    comparison_snapshot_ids=refs,
                ),
                target_snapshot_id=snapshot_id,
                slot="filter",
                role="filter",
            )
        except FAILURES as exc:
            runtime.fail(attempt, str(exc))
            outcomes[attempt] = dict(status="failed", snapshot_id=None, attempt=attempt, edit_base=edit_base)
            continue

        norm = _normalize_prompt(prompt_text)
        if not check.accepted:
            runtime.finish_attempt(attempt, "rejected_filter", check.reason, parent=edit_base, candidate=snapshot_id)
            if check.reason == "duplicate_instruction":
                existing = state["prompt_to_sid"].get(norm)
                if existing is not None and _is_retained(state, existing):
                    outcomes[attempt] = dict(
                        status="duplicate", snapshot_id=existing, attempt=attempt, edit_base=edit_base
                    )
                elif norm in in_batch_norms:
                    pending_duplicates[attempt] = in_batch_norms.get(norm)
                    outcomes[attempt] = dict(
                        status="pending_duplicate", snapshot_id=None, attempt=attempt, edit_base=edit_base
                    )
                else:
                    outcomes[attempt] = dict(
                        status="rejected_filter", snapshot_id=None, attempt=attempt, edit_base=edit_base
                    )
            else:
                outcomes[attempt] = dict(
                    status="rejected_filter", snapshot_id=None, attempt=attempt, edit_base=edit_base
                )
            continue

        if config["deduplicate_population"]:
            comparison_sids.append(snapshot_id)
            in_batch_norms[norm] = attempt
        to_evaluate.append(
            dict(
                attempt=attempt,
                edit_base=edit_base,
                snapshot_id=snapshot_id,
                prompt=prompt_text,
                mark=job["mark"],
            )
        )
    return outcomes, to_evaluate, pending_duplicates


def _produce_batch(
    runtime,
    config: dict,
    state: dict,
    baseline_val: dict,
    baseline_train: dict,
    jobs: list[dict],
    target_path: str,
    train_ids: tuple[str, ...],
    metric: str,
) -> tuple[list[dict], bool]:
    """Run optimize -> filter -> train-evaluate for a batch of evolutionary jobs."""
    outcomes: dict[str, dict] = {}
    pending_jobs: list[dict] = []
    started_attempts = state.setdefault("started_attempts", [])
    started_set = set(started_attempts)
    max_attempts = int(getattr(runtime, "max_attempts", 0) or 0)
    hit_attempt_limit = False

    for job in jobs:
        attempt = job["attempt"]
        restored = _restore_completed_job(runtime, state, job, metric)
        if restored is not None:
            if attempt not in started_set:
                started_attempts.append(attempt)
                started_set.add(attempt)
            outcomes[attempt] = restored
            continue
        already_started = runtime.started(attempt)
        if runtime.stop_reason() and not already_started:
            raise BudgetExhausted(runtime.stop_reason())
        if not already_started and max_attempts > 0 and len(started_attempts) >= max_attempts:
            hit_attempt_limit = True
            outcomes[attempt] = dict(
                status="skipped_limit", snapshot_id=None, attempt=attempt, edit_base=job["edit_base"]
            )
            continue
        runtime.start(attempt, parent=job["edit_base"], round_number=job.get("round_number"))
        if attempt not in started_set:
            started_attempts.append(attempt)
            started_set.add(attempt)
        pending_jobs.append(job)

    if pending_jobs:
        try:
            opt_results, opt_errors = _execute_optimize_phase(
                runtime, baseline_val, pending_jobs, config["max_workers"]
            )
            screened, to_evaluate, pending_duplicates = _screen_mutations(
                runtime,
                config,
                state,
                baseline_val,
                baseline_train,
                pending_jobs,
                opt_results,
                opt_errors,
                target_path,
            )
            outcomes.update(screened)
            eval_results, eval_errors = _execute_eval_phase(runtime, to_evaluate, train_ids, config["max_workers"])
        except BudgetExhausted:
            stop_msg = runtime.stop_reason() or "budget_exhausted"
            for job in pending_jobs:
                attempt = job["attempt"]
                if runtime.terminal(attempt) is None:
                    runtime.fail(attempt, stop_msg)
            raise

        for item in to_evaluate:
            attempt = item["attempt"]
            if attempt in eval_errors:
                runtime.fail(attempt, str(eval_errors.get(attempt)))
                outcomes[attempt] = dict(
                    status="failed", snapshot_id=None, attempt=attempt, edit_base=item["edit_base"]
                )
                continue
            report = eval_results.get(attempt)
            if report is None or not report.get("complete"):
                runtime.fail(attempt, "Train evaluation did not complete")
                outcomes[attempt] = dict(
                    status="failed", snapshot_id=None, attempt=attempt, edit_base=item["edit_base"]
                )
                continue
            score = _metric_value(report, metric)
            eval_id = report["evaluation_id"]
            _register_entry(
                state,
                snapshot_id=item["snapshot_id"],
                eval_id=eval_id,
                prompt_text=item["prompt"],
                score=score,
                mark=item["mark"],
                attempt_id=attempt,
                retained=False,
            )
            outcomes[attempt] = dict(
                status="evaluated",
                snapshot_id=item["snapshot_id"],
                attempt=attempt,
                edit_base=item["edit_base"],
                eval_id=eval_id,
                score=score,
                prompt=item["prompt"],
                mark=item["mark"],
                decided=False,
                admitted=False,
            )

        for dup_attempt, orig_attempt in pending_duplicates.items():
            orig = outcomes.get(orig_attempt) or {}
            resolved_id = orig.get("snapshot_id") if orig.get("status") == "evaluated" else None
            dup_entry = outcomes.get(dup_attempt) or {}
            outcomes[dup_attempt] = dict(
                status="duplicate" if resolved_id else "rejected_filter",
                snapshot_id=resolved_id,
                attempt=dup_attempt,
                edit_base=dup_entry.get("edit_base"),
            )

    return [outcomes.get(job["attempt"], {}) for job in jobs], hit_attempt_limit


def _finalize_attempt_decision(
    runtime,
    state: dict,
    outcome: dict,
    *,
    admitted: bool,
    reason: str,
) -> None:
    if outcome.get("status") != "evaluated" or outcome.get("decided"):
        return
    attempt = outcome["attempt"]
    snapshot_id = outcome["snapshot_id"]
    edit_base = outcome["edit_base"]
    terminal = runtime.terminal(attempt)
    if terminal is not None:
        actual_admitted = terminal.get("status") == "updated"
    else:
        actual_admitted = admitted
        if admitted:
            runtime.retain_update(attempt, edit_base, snapshot_id, reason)
        else:
            runtime.finish_attempt(attempt, "rejected_gate", reason, parent=edit_base, candidate=snapshot_id)
    entry = state.get("registry", {}).get(snapshot_id)
    if entry is not None:
        entry["retained"] = actual_admitted
        if actual_admitted:
            norm = _normalize_prompt(entry.get("prompt", ""))
            if norm and norm not in state["prompt_to_sid"]:
                state["prompt_to_sid"][norm] = snapshot_id
    outcome["decided"] = True
    outcome["admitted"] = actual_admitted


def _record_job_outcomes(runtime, outcomes: list[dict]) -> None:
    recorded = False
    for outcome in outcomes:
        if not outcome or outcome.get("status") == "skipped_limit":
            continue
        key = f"evoprompt:job:{outcome['attempt']}"
        if runtime.load_record(key) is None:
            runtime.record(key, outcome)
            recorded = True
    if recorded:
        runtime.checkpoint("evoprompt:slot-recorded")


def _initialize_population(
    runtime,
    config: dict,
    root: str,
    target_path: str,
    root_prompt: str,
    baseline_val: dict,
    baseline_train: dict,
    train_ids: tuple[str, ...],
    metric: str,
    direction: str,
) -> tuple[dict, bool]:
    root_score = _metric_value(baseline_train, metric)
    state: dict = dict(
        population=[],
        cur_best_id=root,
        registry={},
        prompt_to_sid={},
        started_attempts=[],
    )
    _register_entry(
        state,
        snapshot_id=root,
        eval_id=baseline_train["evaluation_id"],
        prompt_text=root_prompt,
        score=root_score,
        mark="root",
        attempt_id=None,
        retained=True,
    )

    popsize = config["popsize"]
    rng = random.Random(runtime_seed(runtime, config))
    pool_ids = [root]
    seed_outcomes: list[dict] = []
    hit_limit = False

    extra_prompts = config["initial_prompts"]
    if extra_prompts:
        seed_jobs = []
        seen_seed_norms = {_normalize_prompt(root_prompt)}
        for idx, prompt_text in enumerate(extra_prompts):
            norm_seed = _normalize_prompt(prompt_text)
            if norm_seed in seen_seed_norms:
                continue
            seen_seed_norms.add(norm_seed)
            seed_jobs.append(
                dict(
                    attempt=f"attempt-0-seed-{idx}",
                    edit_base=root,
                    source_ids=(),
                    mark="manual",
                    round_number=None,
                    summary=f"Materialize manual seed prompt {idx}",
                    payload=dict(operation="seed", target_path=target_path, prompt=prompt_text),
                )
            )
        if seed_jobs:
            seed_outcomes, hit_limit = _produce_batch(
                runtime, config, state, baseline_val, baseline_train, seed_jobs, target_path, train_ids, metric
            )
            for outcome in seed_outcomes:
                sid = outcome.get("snapshot_id")
                if outcome.get("status") == "evaluated" and sid and sid not in pool_ids:
                    pool_ids.append(sid)

    ranked_pool = _rank_ids(pool_ids, state["registry"], direction)
    if extra_prompts:
        selected_seeds = _select_k_init(config["initial_mode"], ranked_pool, popsize, rng)
    else:
        selected_seeds = [root]

    selected_seed_set = set(selected_seeds)
    for outcome in seed_outcomes:
        sid = outcome.get("snapshot_id")
        admitted = sid in selected_seed_set
        reason = "EvoPrompt selected initial seed" if admitted else "EvoPrompt initial seed pruned by initial_mode"
        _finalize_attempt_decision(runtime, state, outcome, admitted=admitted, reason=reason)
    _record_job_outcomes(runtime, seed_outcomes)

    population = [sid for sid in selected_seeds if _is_retained(state, sid)] or [root]
    needed_para = popsize - len(population)
    if needed_para > 0 and not hit_limit:
        para_jobs = []
        for idx in range(needed_para):
            source_id = population[idx % len(population)]
            source_prompt = state["registry"].get(source_id, {}).get("prompt", "")
            para_jobs.append(
                dict(
                    attempt=f"attempt-0-init-{idx}",
                    edit_base=root,
                    source_ids=(source_id,) if source_id != root else (),
                    mark="para",
                    round_number=None,
                    summary=f"Paraphrase initial prompt {idx} from {source_id}",
                    payload=dict(
                        operation="paraphrase",
                        target_path=target_path,
                        prompt=source_prompt,
                        max_generation_retries=config["max_generation_retries"],
                    ),
                )
            )
        para_outcomes, hit_limit = _produce_batch(
            runtime, config, state, baseline_val, baseline_train, para_jobs, target_path, train_ids, metric
        )
        base_seeds = list(population)
        for idx, outcome in enumerate(para_outcomes):
            source_id = base_seeds[idx % len(base_seeds)]
            sid = outcome.get("snapshot_id")
            if outcome.get("status") == "evaluated" and sid:
                _finalize_attempt_decision(
                    runtime, state, outcome, admitted=True, reason="EvoPrompt initial paraphrase variation"
                )
                population.append(sid)
            elif sid and _is_retained(state, sid):
                population.append(sid)
            elif outcome.get("status") != "skipped_limit":
                population.append(source_id)
        _record_job_outcomes(runtime, para_outcomes)

    while len(population) < popsize and not hit_limit:
        population.append(population[0])
    state["population"] = population[:popsize]
    fallback_best = state["population"][0] if state["population"] else root
    state["cur_best_id"] = _best_in_population(state["population"], state["registry"], direction, fallback_best)
    runtime.record("evoprompt:init:state", state)
    runtime.checkpoint("evoprompt:init-committed")
    return state, hit_limit


def _make_de_job(
    state: dict,
    config: dict,
    root: str,
    gen: int,
    slot: int,
    donors: tuple[str, str, str],
    target_path: str,
    demo_domain: str,
) -> dict:
    old_id = state["population"][slot]
    a_id, b_id, c_id = donors
    reg = state["registry"]
    source_ids = (old_id, a_id, b_id) if config["template"] == "v2" else (old_id, a_id, b_id, c_id)
    return dict(
        attempt=f"attempt-{gen + 1}-slot-{slot}",
        edit_base=root,
        source_ids=source_ids,
        mark="evoluted",
        round_number=gen + 1,
        summary=f"EvoPrompt DE gen {gen + 1} slot {slot}",
        payload=dict(
            operation="de",
            target_path=target_path,
            prompt0=reg.get(old_id, {}).get("prompt", ""),
            prompt1=reg.get(a_id, {}).get("prompt", ""),
            prompt2=reg.get(b_id, {}).get("prompt", ""),
            prompt3=reg.get(c_id, {}).get("prompt", ""),
            template=config["template"],
            demo_domain=demo_domain,
            max_generation_retries=config["max_generation_retries"],
        ),
    )


def _apply_de_slot_outcome(
    runtime,
    state: dict,
    slot: int,
    old_id: str,
    outcome: dict,
    direction: str,
    *,
    force_admit: bool = False,
) -> str:
    reg = state["registry"]
    old_score = float(reg.get(old_id, {}).get("score", 0.0))
    cand_id = outcome.get("snapshot_id")
    cand_entry = reg.get(cand_id) if cand_id else None
    is_evaluated = outcome.get("status") == "evaluated"
    can_use = cand_entry is not None and (is_evaluated or _is_retained(state, cand_id))
    wins_slot = can_use and cand_id != old_id and _is_better(cand_entry["score"], old_score, direction)
    if wins_slot or (is_evaluated and force_admit):
        reason = (
            f"DE replaced slot {slot} ({old_score:.4f} -> {cand_entry['score']:.4f})"
            if wins_slot
            else f"DE retained shared parallel candidate from slot {slot} (score={cand_entry['score']:.4f})"
        )
        _finalize_attempt_decision(runtime, state, outcome, admitted=True, reason=reason)
        if wins_slot:
            cur_best_score = float(reg.get(state["cur_best_id"], {}).get("score", old_score))
            if _is_better(cand_entry["score"], cur_best_score, direction):
                state["cur_best_id"] = cand_id
            return cand_id
        return old_id
    cand_score = cand_entry["score"] if cand_entry is not None else old_score
    reason = f"DE retained slot {slot} incumbent ({old_score:.4f} vs {cand_score:.4f})"
    _finalize_attempt_decision(runtime, state, outcome, admitted=False, reason=reason)
    return old_id


@dataclass(frozen=True)
class _EvoGenerationContext:
    runtime: object
    config: dict
    root: str
    state: dict
    baseline_val: dict
    baseline_train: dict
    target_path: str
    train_ids: tuple[str, ...]
    metric: str
    direction: str
    rng: random.Random


def _run_de_generation(ctx: _EvoGenerationContext, gen: int) -> bool:
    runtime = ctx.runtime
    config = ctx.config
    root = ctx.root
    state = ctx.state
    baseline_val = ctx.baseline_val
    baseline_train = ctx.baseline_train
    target_path = ctx.target_path
    train_ids = ctx.train_ids
    metric = ctx.metric
    direction = ctx.direction
    rng = ctx.rng
    popsize = config["popsize"]
    demo_domain = _resolve_demo_domain(config)
    old_pop = list(state["population"])
    donor_plan: list[tuple[str, str, str]] = []
    for slot in range(popsize):
        others = [old_pop[k] for k in range(popsize) if k != slot]
        sampled = rng.sample(others, 3)
        donor_plan.append((sampled[0], sampled[1], sampled[2]))

    new_pop: list[str] = []
    hit_limit = False
    if config["max_workers"] <= 1:
        for slot in range(popsize):
            a_id, b_id, c_id = donor_plan[slot]
            if not config["donor_random"]:
                c_id = state["cur_best_id"]
            job = _make_de_job(state, config, root, gen, slot, (a_id, b_id, c_id), target_path, demo_domain)
            outcomes, slot_hit_limit = _produce_batch(
                runtime, config, state, baseline_val, baseline_train, [job], target_path, train_ids, metric
            )
            if slot_hit_limit:
                hit_limit = True
                new_pop.extend(old_pop[slot:])
                break
            winner = _apply_de_slot_outcome(runtime, state, slot, old_pop[slot], outcomes[0], direction)
            _record_job_outcomes(runtime, outcomes)
            new_pop.append(winner)
    else:
        best_at_gen_start = state["cur_best_id"]
        jobs = []
        for slot in range(popsize):
            a_id, b_id, c_id = donor_plan[slot]
            if not config["donor_random"]:
                c_id = best_at_gen_start
            jobs.append(_make_de_job(state, config, root, gen, slot, (a_id, b_id, c_id), target_path, demo_domain))
        outcomes, hit_limit = _produce_batch(
            runtime, config, state, baseline_val, baseline_train, jobs, target_path, train_ids, metric
        )
        reg = state["registry"]
        needed_sids: set[str] = set()
        for slot, outcome in enumerate(outcomes):
            cand_id = outcome.get("snapshot_id")
            cand_entry = reg.get(cand_id) if cand_id else None
            old_score = float(reg.get(old_pop[slot], {}).get("score", 0.0))
            if (
                cand_entry is not None
                and cand_id != old_pop[slot]
                and _is_better(cand_entry["score"], old_score, direction)
            ):
                needed_sids.add(cand_id)
        for slot, outcome in enumerate(outcomes):
            if outcome.get("status") == "evaluated":
                _apply_de_slot_outcome(
                    runtime,
                    state,
                    slot,
                    old_pop[slot],
                    outcome,
                    direction,
                    force_admit=outcome.get("snapshot_id") in needed_sids,
                )
        for slot, outcome in enumerate(outcomes):
            cand_id = outcome.get("snapshot_id")
            cand_entry = reg.get(cand_id) if cand_id else None
            old_score = float(reg.get(old_pop[slot], {}).get("score", 0.0))
            eligible = cand_entry is not None and _is_retained(state, cand_id)
            if eligible and cand_id != old_pop[slot] and _is_better(cand_entry["score"], old_score, direction):
                new_pop.append(cand_id)
            else:
                new_pop.append(old_pop[slot])
        _record_job_outcomes(runtime, outcomes)

    state["population"] = new_pop
    fallback_best = new_pop[0] if new_pop else root
    state["cur_best_id"] = _best_in_population(new_pop, state["registry"], direction, fallback_best)
    return hit_limit


def _select_ga_parent_pairs(
    population: list[str],
    registry: dict[str, dict],
    sel_mode: str,
    direction: str,
    rng: random.Random,
) -> list[tuple[str, str]]:
    popsize = len(population)
    if sel_mode == "wheel":
        scores = [float(registry.get(sid, {}).get("score", 0.0)) for sid in population]
        weights = _roulette_weights(scores, direction)
        parent_pool = rng.choices(population, weights=weights, k=popsize)
    else:
        parent_pool = list(population)

    pairs: list[tuple[str, str]] = []
    for _ in range(popsize):
        if sel_mode in ("wheel", "random"):
            chosen = rng.sample(parent_pool, 2)
            pairs.append((chosen[0], chosen[1]))
        else:
            group_a = rng.sample(parent_pool, 2)
            group_b = rng.sample(parent_pool, 2)
            score_a0 = float(registry.get(group_a[0], {}).get("score", 0.0))
            score_a1 = float(registry.get(group_a[1], {}).get("score", 0.0))
            score_b0 = float(registry.get(group_b[0], {}).get("score", 0.0))
            score_b1 = float(registry.get(group_b[1], {}).get("score", 0.0))
            cand_a = group_a[1] if _is_better(score_a1, score_a0, direction) else group_a[0]
            cand_b = group_b[1] if _is_better(score_b1, score_b0, direction) else group_b[0]
            pairs.append((cand_a, cand_b))
    return pairs


def _run_ga_generation(ctx: _EvoGenerationContext, gen: int) -> bool:
    runtime = ctx.runtime
    config = ctx.config
    root = ctx.root
    state = ctx.state
    baseline_val = ctx.baseline_val
    baseline_train = ctx.baseline_train
    target_path = ctx.target_path
    train_ids = ctx.train_ids
    metric = ctx.metric
    direction = ctx.direction
    rng = ctx.rng
    popsize = config["popsize"]
    demo_domain = _resolve_demo_domain(config)
    old_pop = list(state["population"])
    reg = state["registry"]
    pairs = _select_ga_parent_pairs(old_pop, reg, config["sel_mode"], direction, rng)

    jobs = []
    for slot, (cand_a, cand_b) in enumerate(pairs):
        jobs.append(
            dict(
                attempt=f"attempt-{gen + 1}-slot-{slot}",
                edit_base=root,
                source_ids=(cand_a, cand_b),
                mark="evoluted",
                round_number=gen + 1,
                summary=f"EvoPrompt GA gen {gen + 1} slot {slot}",
                payload=dict(
                    operation="ga",
                    target_path=target_path,
                    prompt1=reg.get(cand_a, {}).get("prompt", ""),
                    prompt2=reg.get(cand_b, {}).get("prompt", ""),
                    demo_domain=demo_domain,
                    max_generation_retries=config["max_generation_retries"],
                ),
            )
        )

    outcomes, hit_limit = _produce_batch(
        runtime, config, state, baseline_val, baseline_train, jobs, target_path, train_ids, metric
    )

    if config["ga_mode"] == "std":
        next_pop: list[str] = []
        for slot, outcome in enumerate(outcomes):
            sid = outcome.get("snapshot_id")
            if outcome.get("status") == "evaluated" and sid:
                score = float(reg.get(sid, {}).get("score", 0.0))
                _finalize_attempt_decision(
                    runtime, state, outcome, admitted=True, reason=f"GA std replaced slot {slot} (score={score:.4f})"
                )
                next_pop.append(sid)
            elif sid and _is_retained(state, sid):
                next_pop.append(sid)
            else:
                next_pop.append(old_pop[slot])
        state["population"] = next_pop
    else:
        combined: list[str] = []
        seen_norms: set[str] = set()
        for sid in old_pop:
            norm = _normalize_prompt(reg.get(sid, {}).get("prompt", ""))
            if norm not in seen_norms:
                seen_norms.add(norm)
                combined.append(sid)
        for outcome in outcomes:
            sid = outcome.get("snapshot_id")
            usable = outcome.get("status") == "evaluated" or _is_retained(state, sid)
            if sid and sid in reg and usable:
                norm = _normalize_prompt(reg.get(sid, {}).get("prompt", ""))
                if norm not in seen_norms:
                    seen_norms.add(norm)
                    combined.append(sid)
        ranked = _rank_ids(combined, reg, direction)
        survivors = list(ranked[:popsize])
        while len(survivors) < popsize:
            survivors.append(survivors[0] if survivors else old_pop[0])
        survivor_set = set(survivors)
        for outcome in outcomes:
            sid = outcome.get("snapshot_id")
            admitted = sid in survivor_set
            score = float(reg.get(sid, {}).get("score", 0.0)) if sid and sid in reg else 0.0
            reason = (
                f"GA topk admitted into top-{popsize} (score={score:.4f})"
                if admitted
                else f"GA topk pruned outside top-{popsize} (score={score:.4f})"
            )
            _finalize_attempt_decision(runtime, state, outcome, admitted=admitted, reason=reason)
        state["population"] = [sid for sid in survivors if _is_retained(state, sid)] or list(old_pop)

    _record_job_outcomes(runtime, outcomes)
    fallback_best = state["population"][0] if state["population"] else root
    state["cur_best_id"] = _best_in_population(state["population"], reg, direction, fallback_best)
    return hit_limit


def _select_best_on_val(
    runtime,
    root: str,
    baseline_val: dict,
    state: dict,
    metric: str,
    direction: str,
    max_val_candidates: int,
) -> tuple[str, str]:
    best_snapshot = root
    best_eval_id = "baseline"
    best_score = _metric_value(baseline_val, metric)

    reg = state["registry"]
    candidates = list(dict.fromkeys([*state["population"], state["cur_best_id"]]))
    non_root = [sid for sid in candidates if sid != root and sid in reg]
    ranked = _rank_ids(non_root, reg, direction)
    shortlist = ranked[:max_val_candidates]

    for idx, snapshot_id in enumerate(shortlist):
        eval_id = f"evoprompt:val:{idx}:{snapshot_id}"
        if runtime.stop_reason() and _get_evaluation_report(runtime, eval_id) is None:
            break
        try:
            report = runtime.evaluate(eval_id, snapshot_id, "val")
        except BudgetExhausted:
            break
        except FAILURES:
            continue
        if not report.get("complete"):
            continue
        score = _metric_value(report, metric)
        if _is_better(score, best_score, direction):
            best_score = score
            best_snapshot = snapshot_id
            best_eval_id = report["evaluation_id"]
    return best_snapshot, best_eval_id


class EvoPromptOrchestrator:
    """Population-based discrete prompt evolution (GA and DE) with held-out Validation selection."""

    @staticmethod
    def run(ctx):
        runtime, config, root = ctx.runtime, normalize_config(dict(ctx.config)), ctx.root
        metric = runtime.config["primary_metric"]
        if metric is None:
            raise InvalidEvaluationResult("EvoPrompt requires a declared primary metric")

        target_path, root_prompt = _resolve_target_prompt(runtime, root)
        train_ids = tuple(task.task_id for task in runtime.tasks if task.split == "train")
        val_ids = tuple(task.task_id for task in runtime.tasks if task.split == "val")
        if not train_ids or not val_ids:
            raise InvalidEvaluationResult("EvoPrompt requires nonempty Train and Validation splits")

        baseline_val = runtime.evaluate("baseline", root, "val")
        if not baseline_val.get("complete"):
            return runtime.finish_selected(runtime.stop_reason() or "baseline_failed", [], None)
        if metric not in baseline_val["conditions"]["metrics"]:
            raise InvalidEvaluationResult("EvoPrompt primary metric must be declared by the Benchmark")
        direction = baseline_val["conditions"]["metrics"][metric]["direction"]

        if runtime.max_attempts == 0:
            return runtime.finish_selected("attempt_limit", [root], root, selected_evaluation="baseline")

        baseline_train = runtime.evaluate(INIT_ROOT_EVAL, root, "train", task_ids=train_ids)
        if not baseline_train.get("complete"):
            return runtime.finish_selected(
                runtime.stop_reason() or "baseline_failed", [root], root, selected_evaluation="baseline"
            )

        start, imported = runtime.import_round("evoprompt")
        reason = "max_generations"
        init_hit_limit = False
        if imported is not None:
            state = copy.deepcopy(imported)
        else:
            saved_init = runtime.load_record("evoprompt:init:state")
            if saved_init is not None:
                state = copy.deepcopy(saved_init)
            else:
                try:
                    state, init_hit_limit = _initialize_population(
                        runtime,
                        config,
                        root,
                        target_path,
                        root_prompt,
                        baseline_val,
                        baseline_train,
                        train_ids,
                        metric,
                        direction,
                    )
                except BudgetExhausted:
                    reason = runtime.stop_reason() or "budget_exhausted"
                    return runtime.finish_selected(reason, [root], root, selected_evaluation="baseline")

        if init_hit_limit:
            reason = "attempt_limit"
        else:
            for gen in runtime.rounds("evoprompt", start, limit=config["budget"]):
                saved_gen = runtime.load_record(f"evoprompt:gen:{gen}:state")
                if saved_gen is not None:
                    state = copy.deepcopy(saved_gen)
                    retained_round = [
                        sid
                        for sid in dict.fromkeys([root, *state["population"], state["cur_best_id"]])
                        if _is_retained(state, sid)
                    ]
                    runtime.commit_round("evoprompt", gen, state, retained_round)
                    continue

                first_attempt = f"attempt-{gen + 1}-slot-0"
                if runtime.stop_reason() and not runtime.started(first_attempt):
                    reason = runtime.stop_reason()
                    break
                started_attempts = state.get("started_attempts") or []
                at_limit = runtime.max_attempts > 0 and len(started_attempts) >= runtime.max_attempts
                if at_limit and not runtime.started(first_attempt):
                    reason = "attempt_limit"
                    break

                rng = random.Random(runtime_seed(runtime, config) + (gen + 1) * 1009)
                gen_ctx = _EvoGenerationContext(
                    runtime=runtime,
                    config=config,
                    root=root,
                    state=state,
                    baseline_val=baseline_val,
                    baseline_train=baseline_train,
                    target_path=target_path,
                    train_ids=train_ids,
                    metric=metric,
                    direction=direction,
                    rng=rng,
                )
                try:
                    if config["evo_mode"] == "de":
                        gen_hit_limit = _run_de_generation(gen_ctx, gen)
                    else:
                        gen_hit_limit = _run_ga_generation(gen_ctx, gen)
                except BudgetExhausted:
                    reason = runtime.stop_reason() or "budget_exhausted"
                    break

                runtime.record(f"evoprompt:gen:{gen}:state", state)
                retained_round = [
                    sid
                    for sid in dict.fromkeys([root, *state["population"], state["cur_best_id"]])
                    if _is_retained(state, sid)
                ]
                runtime.commit_round("evoprompt", gen, state, retained_round)
                runtime.checkpoint("evoprompt:generation-committed")
                if gen_hit_limit:
                    reason = "attempt_limit"
                    break
                if runtime.stop_reason():
                    reason = runtime.stop_reason()
                    break

        retained = [
            sid
            for sid in dict.fromkeys([root, *state["population"], state["cur_best_id"]])
            if _is_retained(state, sid)
        ] or [root]
        best_snapshot, best_val_id = _select_best_on_val(
            runtime, root, baseline_val, state, metric, direction, config["max_val_candidates"]
        )
        runtime.promote(best_snapshot, key="evoprompt:promotion")
        return runtime.finish_selected(
            reason,
            retained,
            best_snapshot,
            selected_evaluation=best_val_id,
            evoprompt_mode=config["evo_mode"],
        )


Orchestrator = EvoPromptOrchestrator
