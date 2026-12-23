# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Two-stage evaluation verdict states, failure taxonomy, parsing, and aggregation."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from typing import Any, Literal  # noqa: F401

from corsi.contracts.evaluation import (
    EvaluationOutcome as EvaluationOutcome,
)
from corsi.contracts.evaluation import (
    NoVerdictCategory as NoVerdictCategory,
)
from corsi.contracts.evaluation import (
    VerdictState as VerdictState,
)


def _is_finite_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def aggregate_outcomes(outcomes: Sequence[EvaluationOutcome]) -> dict[str, object]:
    """Aggregate evaluation outcomes without coercing NO_VERDICT infra faults to 0.0."""
    graded_scores: list[float] = []
    no_verdict_count = 0
    guardrail_rejected_count = 0

    for outcome in outcomes:
        if outcome.verdict_state == VerdictState.GRADED:
            if outcome.score is None:
                raise ValueError("GRADED outcome requires a finite score")
            graded_scores.append(outcome.score)
        elif outcome.verdict_state == VerdictState.NO_VERDICT:
            no_verdict_count += 1
        elif outcome.verdict_state == VerdictState.GUARDRAIL_REJECTED:
            guardrail_rejected_count += 1

    total = len(outcomes)
    graded_count = len(graded_scores)
    judged_mean_score: float | None = sum(graded_scores) / graded_count if graded_count > 0 else None

    conservative_denom = graded_count + guardrail_rejected_count
    conservative_mean_score: float | None = (
        sum(graded_scores) / conservative_denom if conservative_denom > 0 else None
    )

    return {
        "total": total,
        "graded_count": graded_count,
        "no_verdict_count": no_verdict_count,
        "guardrail_rejected_count": guardrail_rejected_count,
        "no_verdict_rate": no_verdict_count / total if total > 0 else 0.0,
        "graded_scores": graded_scores,
        "judged_mean_score": judged_mean_score,
        "conservative_mean_score": conservative_mean_score,
    }


def _invalid_verifier_outcome(
    *,
    task_id: str,
    execution_id: str,
    detail: str,
    source_execution_id: str | None = None,
    agent_execution: str | None = "executed",
) -> EvaluationOutcome:
    return EvaluationOutcome(
        task_id=task_id,
        execution_id=execution_id,
        verdict_state=VerdictState.NO_VERDICT,
        has_verdict=False,
        score=None,
        failure_category=NoVerdictCategory.VERIFIER_OUTPUT_INVALID,
        source_execution_id=source_execution_id,
        agent_execution=agent_execution,
        detail=detail,
    )


def parse_verifier_reward(
    raw_bytes: bytes | None,
    *,
    fmt: Literal["json", "txt"] = "txt",
    task_id: str,
    execution_id: str,
    source_execution_id: str | None = None,
    agent_execution: str | None = "executed",
) -> EvaluationOutcome:
    """Parse Stage B reward output into GRADED or NO_VERDICT(VERIFIER_OUTPUT_INVALID)."""
    if fmt not in ("json", "txt"):
        raise ValueError(f"Unsupported reward format: {fmt!r}")

    if raw_bytes is None:
        return _invalid_verifier_outcome(
            task_id=task_id,
            execution_id=execution_id,
            detail="Verifier reward file missing",
            source_execution_id=source_execution_id,
            agent_execution=agent_execution,
        )

    try:
        text = raw_bytes.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        return _invalid_verifier_outcome(
            task_id=task_id,
            execution_id=execution_id,
            detail=f"Verifier reward is not valid UTF-8: {exc}",
            source_execution_id=source_execution_id,
            agent_execution=agent_execution,
        )

    if not text:
        return _invalid_verifier_outcome(
            task_id=task_id,
            execution_id=execution_id,
            detail="Verifier reward file is empty",
            source_execution_id=source_execution_id,
            agent_execution=agent_execution,
        )

    if fmt == "txt":
        try:
            parsed = float(text)
        except ValueError:
            return _invalid_verifier_outcome(
                task_id=task_id,
                execution_id=execution_id,
                detail=f"Non-numeric reward text: {text!r}",
                source_execution_id=source_execution_id,
                agent_execution=agent_execution,
            )
        if not math.isfinite(parsed):
            return _invalid_verifier_outcome(
                task_id=task_id,
                execution_id=execution_id,
                detail=f"Non-finite reward value: {text!r}",
                source_execution_id=source_execution_id,
                agent_execution=agent_execution,
            )
        return EvaluationOutcome(
            task_id=task_id,
            execution_id=execution_id,
            verdict_state=VerdictState.GRADED,
            has_verdict=True,
            score=parsed,
            failure_category=None,
            source_execution_id=source_execution_id,
            agent_execution=agent_execution,
        )

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return _invalid_verifier_outcome(
            task_id=task_id,
            execution_id=execution_id,
            detail=f"Malformed reward JSON: {exc}",
            source_execution_id=source_execution_id,
            agent_execution=agent_execution,
        )

    if not isinstance(data, dict):
        return _invalid_verifier_outcome(
            task_id=task_id,
            execution_id=execution_id,
            detail="Reward JSON root must be an object",
            source_execution_id=source_execution_id,
            agent_execution=agent_execution,
        )

    if "reward" in data:
        value = data["reward"]
    elif "score" in data:
        value = data["score"]
    else:
        return _invalid_verifier_outcome(
            task_id=task_id,
            execution_id=execution_id,
            detail="Reward JSON missing 'reward' or 'score' key",
            source_execution_id=source_execution_id,
            agent_execution=agent_execution,
        )

    if not _is_finite_number(value):
        return _invalid_verifier_outcome(
            task_id=task_id,
            execution_id=execution_id,
            detail=f"Invalid JSON reward value: {value!r}",
            source_execution_id=source_execution_id,
            agent_execution=agent_execution,
        )

    return EvaluationOutcome(
        task_id=task_id,
        execution_id=execution_id,
        verdict_state=VerdictState.GRADED,
        has_verdict=True,
        score=float(value),
        failure_category=None,
        source_execution_id=source_execution_id,
        agent_execution=agent_execution,
    )


_TIMEOUT_MARKERS: tuple[str, ...] = ("timeout", "timed out", "time limit", "deadline", "working_limit")
_GUARDRAIL_MARKERS: tuple[str, ...] = (
    "scopeviolation",
    "surfaceviolation",
    "securityprobeerror",
    "scope violation",
    "surface violation",
    "security probe",
)


def _has_timeout_evidence(item: Mapping[str, Any]) -> bool:
    reason = str(item.get("reason") or "").lower()
    if any(marker in reason for marker in _TIMEOUT_MARKERS):
        return True
    calls = item.get("calls")
    if not isinstance(calls, Sequence) or isinstance(calls, (str, bytes)):
        return False
    for call in calls:
        if not isinstance(call, Mapping):
            continue
        error = str(call.get("error") or "").lower()
        if any(marker in error for marker in _TIMEOUT_MARKERS):
            return True
        facts = call.get("failure_facts")
        if isinstance(facts, Mapping) and (facts.get("timed_out") is True or facts.get("exit_code") == 124):
            return True
    return False


def _is_guardrail_violation(item: Mapping[str, Any]) -> bool:
    if item.get("failure_kind") == "guardrail":
        return True
    reason = str(item.get("reason") or "").lower()
    if any(marker in reason for marker in _GUARDRAIL_MARKERS):
        return True
    calls = item.get("calls")
    if not isinstance(calls, Sequence) or isinstance(calls, (str, bytes)):
        return False
    for call in calls:
        if not isinstance(call, Mapping):
            continue
        error = str(call.get("error") or "").lower()
        if any(marker in error for marker in _GUARDRAIL_MARKERS):
            return True
        facts = call.get("failure_facts")
        if isinstance(facts, Mapping):
            kind = str(facts.get("failure_kind") or "").lower()
            if any(marker in kind for marker in _GUARDRAIL_MARKERS):
                return True
    return False


def _infer_no_verdict_category(item: Mapping[str, Any]) -> NoVerdictCategory:
    if _has_timeout_evidence(item):
        return NoVerdictCategory.EXEC_TIMEOUT_124
    status = item.get("status")
    failed_stage = item.get("failed_stage")
    if status == "graded" or failed_stage == "grade":
        return NoVerdictCategory.VERIFIER_OUTPUT_INVALID
    if status == "cancelled":
        return NoVerdictCategory.CANCELLED
    if status == "not_started" or failed_stage == "execute" or item.get("failure_kind") == "facility":
        return NoVerdictCategory.PREFLIGHT_UNAVAILABLE
    return NoVerdictCategory.VERIFIER_OUTPUT_INVALID


def outcome_from_task_eval_result(
    item: Mapping[str, Any],
    primary_metric: str,
    *,
    execution_id: str = "",
) -> EvaluationOutcome:
    """Convert a TaskEvalResult item into an explicit EvaluationOutcome."""
    task_id = str(item.get("task_id", ""))
    resolved_exec_id = execution_id or str(item.get("execution_id") or f"{task_id}:{item.get('repetition', 0)}")
    status = item.get("status")
    scores = item.get("scores")

    if status == "graded" and isinstance(scores, Mapping):
        raw_score = scores.get(primary_metric)
        if _is_finite_number(raw_score):
            return EvaluationOutcome(
                task_id=task_id,
                execution_id=resolved_exec_id,
                verdict_state=VerdictState.GRADED,
                has_verdict=True,
                score=float(raw_score),
                failure_category=None,
            )

    agent_execution = "not_executed" if status == "not_started" else "executed"
    if _is_guardrail_violation(item):
        return EvaluationOutcome(
            task_id=task_id,
            execution_id=resolved_exec_id,
            verdict_state=VerdictState.GUARDRAIL_REJECTED,
            has_verdict=False,
            score=None,
            failure_category=None,
            agent_execution=agent_execution,
            detail=str(item.get("reason") or ""),
        )
    return EvaluationOutcome(
        task_id=task_id,
        execution_id=resolved_exec_id,
        verdict_state=VerdictState.NO_VERDICT,
        has_verdict=False,
        score=None,
        failure_category=_infer_no_verdict_category(item),
        agent_execution=agent_execution,
        detail=str(item.get("reason") or ""),
    )


def verdict_summary_from_items(
    items: Sequence[Mapping[str, Any]],
    primary_metric: str,
) -> dict[str, object]:
    """Summarize items without coercing NO_VERDICT infra faults to 0.0."""
    outcomes = [outcome_from_task_eval_result(item, primary_metric) for item in items]
    agg = aggregate_outcomes(outcomes)
    return {
        "judged_mean_score": agg["judged_mean_score"],
        "no_verdict_count": agg["no_verdict_count"],
        "guardrail_rejected_count": agg["guardrail_rejected_count"],
    }
