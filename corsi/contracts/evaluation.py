# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""S_05 JSON-interoperable reports shared by operators and substrate."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from math import isfinite
from types import MappingProxyType
from typing import NotRequired, TypedDict

from corsi.contracts.benchmark import GradingMetering, MetricDefinition, validate_metrics


class ExecutionUncertain(RuntimeError):
    """A previous call cannot yet be proven terminated and safe to resume."""


@dataclass(frozen=True)
class Recovery:
    """Bounded retry and backoff parameters for recoverable executions."""

    max_retries: int = 2
    initial_delay: int | float = 1
    max_delay: int | float = 30


class VerdictState(StrEnum):
    """Explicit outcome states distinguishing real grades from infra faults and guardrails."""

    GRADED = "GRADED"
    NO_VERDICT = "NO_VERDICT"
    GUARDRAIL_REJECTED = "GUARDRAIL_REJECTED"


class NoVerdictCategory(StrEnum):
    """Typed infrastructure or verifier failure categories that never collapse to score 0.0."""

    PREFLIGHT_UNAVAILABLE = "PREFLIGHT_UNAVAILABLE"
    SANDBOX_OOM = "SANDBOX_OOM"
    EXEC_TIMEOUT_124 = "EXEC_TIMEOUT_124"
    EGRESS_VAULT_FAULT = "EGRESS_VAULT_FAULT"
    VERIFIER_OUTPUT_INVALID = "VERIFIER_OUTPUT_INVALID"
    ARTIFACT_COLLECTION_FAILED = "ARTIFACT_COLLECTION_FAILED"
    CANCELLED = "CANCELLED"


def _is_finite_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


@dataclass
class EvaluationOutcome:
    """Normalized evaluation verdict produced by two-stage evaluation or regrade."""

    task_id: str
    execution_id: str
    verdict_state: VerdictState
    has_verdict: bool
    score: float | None = None
    failure_category: NoVerdictCategory | None = None
    source_execution_id: str | None = None
    agent_execution: str | None = "executed"
    detail: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.verdict_state, VerdictState):
            self.verdict_state = VerdictState(self.verdict_state)
        if self.failure_category is not None and not isinstance(self.failure_category, NoVerdictCategory):
            self.failure_category = NoVerdictCategory(self.failure_category)

        if self.verdict_state == VerdictState.GRADED:
            if not self.has_verdict:
                raise ValueError("GRADED outcome requires has_verdict=True")
            if not _is_finite_number(self.score):
                raise ValueError(f"GRADED outcome requires a finite numeric score, got {self.score!r}")
            if self.failure_category is not None:
                raise ValueError("GRADED outcome must have failure_category=None")
            self.score = float(self.score)  # type: ignore[arg-type]
            return

        if self.verdict_state == VerdictState.NO_VERDICT:
            if self.has_verdict:
                raise ValueError("NO_VERDICT outcome requires has_verdict=False")
            if self.score is not None:
                raise ValueError("NO_VERDICT outcome must have score=None")
            if self.failure_category is None:
                raise ValueError("NO_VERDICT outcome requires a non-None failure_category")
            return

        if self.has_verdict:
            raise ValueError("GUARDRAIL_REJECTED outcome requires has_verdict=False")
        if self.score is not None:
            raise ValueError("GUARDRAIL_REJECTED outcome must have score=None")


class EvaluationConditions(TypedDict):
    tasks: list[list[str]]
    repetitions: int
    seed: int | None
    grader: str
    runtime: str
    primary_metric: str
    metrics: dict[str, MetricDefinition]
    grading_metering: GradingMetering
    execution_tokens_all_attempts: bool
    failure_scores: dict[str, float]
    execution_timeout: float
    grading_timeout: float
    require_all_graded: NotRequired[bool]
    require_all_attempted: NotRequired[bool]
    score_on_model_call_budget: NotRequired[bool]
    score_on_execution_timeout: NotRequired[bool]


class TaskEvalResult(TypedDict):
    task_id: str
    repetition: int
    snapshot_id: str
    status: str
    scores: dict[str, float]
    calls: list[dict]
    public_feedback: NotRequired[dict]
    evidence_incomplete: NotRequired[bool]


class EvalReport(TypedDict):
    run_id: str
    evaluation_id: str
    snapshot_id: str
    split: str
    conditions: EvaluationConditions
    items: list[TaskEvalResult]
    metrics: dict[str, float]
    complete: bool
    planned: int
    valid: int
    errors: int
    cancelled: int
    not_started: int
    coverage: float
    denominator: int
    missing_policy: str
    failure_scored: int
    aggregator_snapshot_id: NotRequired[str]
    ensemble_members: NotRequired[list[dict]]
    judged_mean_score: NotRequired[float | None]
    no_verdict_count: NotRequired[int]
    guardrail_rejected_count: NotRequired[int]


def _is_bool(value):
    return value is True or value is False


def _finite(value):
    return type(value) in (int, float) and isfinite(value)


TASK_EXECUTION_FAILURE_KINDS = ("model_call_budget", "execution_timeout")


def scored_task_execution_failure(conditions, item):
    """Recognize a settled task failure accepted by a frozen scoring policy."""
    kind = item.get("failure_kind")
    if kind not in TASK_EXECUTION_FAILURE_KINDS or conditions.get(f"score_on_{kind}") is not True:
        return False
    if (item["status"], item.get("failed_stage")) != ("error", "execute"):
        return False
    if item.get("evidence_incomplete") or not item["calls"]:
        return False
    call = item["calls"][-1]
    settled = call["stage"] == "execute" and not (call.get("fatal") or call.get("cancelled"))
    retryable = call.get("retryable", False) is (kind == "execution_timeout")
    return settled and retryable and (call.get("failure_facts") or {}).get("task_failure_kind") == kind


def evaluation_complete(conditions, items):
    if not items or any(item.get("evidence_incomplete") for item in items):
        return False
    if conditions.get("require_all_graded"):
        return all(item["status"] == "graded" or scored_task_execution_failure(conditions, item) for item in items)
    if conditions.get("require_all_attempted"):
        return all(item["status"] in ("graded", "error") for item in items)
    return True


def validate_report(report: dict) -> None:
    """Validate identities and completeness independently of result order."""
    if report["split"] not in ("train", "val", "test") or not all(
        isinstance(report[key], str) and report[key].strip() for key in ("run_id", "evaluation_id", "snapshot_id")
    ):
        raise ValueError("Invalid evaluation identity")
    if "ensemble_members" in report:
        members = report["ensemble_members"]
        if not isinstance(members, list) or not members or any(
            not isinstance(member, dict)
            or not all(isinstance(member.get(key), str) and member[key].strip()
                       for key in ("snapshot_id", "evaluation_id"))
            for member in members
        ):
            raise ValueError("Invalid ensemble members")
    if "aggregator_snapshot_id" in report:
        aggregator = report["aggregator_snapshot_id"]
        if not isinstance(aggregator, str) or not aggregator.strip() or aggregator != report["snapshot_id"]:
            raise ValueError("Invalid aggregator snapshot identity")
    conditions = report["conditions"]
    tasks = conditions["tasks"]
    invalid_conditions = "Invalid evaluation conditions"
    repetitions = conditions["repetitions"]
    if type(repetitions) is not int or repetitions < 1:
        raise ValueError(invalid_conditions)
    if len({t[0] for t in tasks}) != len(tasks) or any(
        len(t) != 2 or not all(isinstance(v, str) and v for v in t) for t in tasks
    ):
        raise ValueError(invalid_conditions)
    validate_metrics(conditions["metrics"])
    if conditions.get("primary_metric") not in conditions["metrics"]:
        raise ValueError("Evaluation primary metric is not declared by Benchmark")
    metering = conditions.get("grading_metering")
    if not isinstance(metering, dict) or metering.keys() != {"mode", "no_model"}:
        raise ValueError("Invalid evaluation grading metering")
    if metering["mode"] not in ("none", "gateway", "external") or not _is_bool(metering["no_model"]):
        raise ValueError("Invalid evaluation grading metering")
    if metering["mode"] != "none" and metering["no_model"]:
        raise ValueError("Invalid evaluation grading metering")
    expected = {
        (task_id, repetition)
        for task_id, _ in report["conditions"]["tasks"]
        for repetition in range(report["conditions"]["repetitions"])
    }
    actual = [(item["task_id"], item["repetition"]) for item in report["items"]]
    if (
        len(actual) != len(set(actual))
        or set(actual) != expected
        or any(item["snapshot_id"] != report["snapshot_id"] for item in report["items"])
    ):
        raise ValueError("Duplicate, extra, missing or incorrectly associated item")
    for item in report["items"]:
        if item["status"] not in ("graded", "error", "cancelled", "not_started"):
            raise ValueError("Invalid item terminal state")
        if item["status"] == "graded" and (
            set(item["scores"]) != set(report["conditions"]["metrics"])
            or not all(_finite(value) for value in item["scores"].values())
        ):
            raise ValueError("Invalid scores")
    failure_scores = conditions["failure_scores"]
    expected_failures = {name: metric["failure_score"] for name, metric in conditions["metrics"].items()}
    if failure_scores != expected_failures or not all(_finite(v) for v in failure_scores.values()):
        raise ValueError("Invalid failure scoring rule")
    for item in report["items"]:
        expected_source = "graded" if item["status"] == "graded" else "failure"
        if set(item.get("scores", {})) != set(failure_scores) or not all(_finite(v) for v in item["scores"].values()):
            raise ValueError("Invalid item scores")
        if item.get("score_source") != expected_source:
            raise ValueError("Invalid score source")
        if expected_source == "failure" and item["scores"] != failure_scores:
            raise ValueError("Missing or inconsistent failure scores")
    if type(report.get("failure_scored")) is not int or report["failure_scored"] != sum(
        i["status"] != "graded" for i in report["items"]
    ):
        raise ValueError("Invalid failure score count")
    if report["missing_policy"] != "failure_score":
        raise ValueError("Failure scoring requires the full planned denominator")
    if not isinstance(conditions.get("require_all_graded", False), bool):
        raise ValueError("Invalid required execution policy")
    if not isinstance(conditions.get("require_all_attempted", False), bool):
        raise ValueError("Invalid attempted execution policy")
    for kind in TASK_EXECUTION_FAILURE_KINDS:
        if not isinstance(conditions.get(f"score_on_{kind}", False), bool):
            raise ValueError(f"Invalid task failure policy for {kind}")
    for item in report["items"]:
        kind = item.get("failure_kind")
        if kind == "model_call_budget" and not scored_task_execution_failure(conditions, item):
            raise ValueError("Invalid scored model call budget failure")
        if kind == "execution_timeout" and conditions.get("score_on_execution_timeout"):
            recovery = report.get("recovery", {})
            retries = item.get("retries")
            exhausted = type(retries) is int and retries == recovery.get("max_retries")
            if not exhausted or not scored_task_execution_failure(conditions, item):
                raise ValueError("Invalid scored execution timeout")
    complete = evaluation_complete(conditions, report["items"])
    if not isinstance(report["complete"], bool) or report["complete"] != complete:
        raise ValueError("Invalid completeness claim")

    counts = {
        status: sum(i["status"] == status for i in report["items"])
        for status in ("graded", "error", "cancelled", "not_started")
    }
    for key, count in dict(
        planned=len(expected),
        valid=counts["graded"],
        errors=counts["error"],
        cancelled=counts["cancelled"],
        not_started=counts["not_started"],
    ).items():
        if type(report[key]) is not int or report[key] != count:
            raise ValueError("Invalid report counts")
    coverage = counts["graded"] / len(expected) if expected else 0
    if not _finite(report["coverage"]) or report["coverage"] != coverage:
        raise ValueError("Invalid coverage")
    denominator = len(expected)
    if report["denominator"] != denominator:
        raise ValueError("Invalid statistical denominator")
    if denominator and (
        set(report["metrics"]) != set(conditions["metrics"]) or not all(_finite(v) for v in report["metrics"].values())
    ):
        raise ValueError("Invalid aggregate metrics")
    if "judged_mean_score" in report:
        judged_mean = report["judged_mean_score"]
        if judged_mean is not None and not _finite(judged_mean):
            raise ValueError("Invalid judged_mean_score")
    for count_key in ("no_verdict_count", "guardrail_rejected_count"):
        if count_key in report:
            count_val = report[count_key]
            if type(count_val) is not int or count_val < 0:
                raise ValueError(f"Invalid {count_key}")


def validate_comparable(candidate: dict, parent: dict) -> None:
    for report in (candidate, parent):
        validate_report(report)
        if report["split"] != "val" or not report["complete"]:
            raise ValueError("Gate requires complete Validation results")
    if candidate["conditions"] != parent["conditions"]:
        raise ValueError("Incomparable evaluation conditions")


@dataclass(frozen=True, kw_only=True)
class RolloutBatch:
    """Result envelope produced by the exploration sampling channel ``rt.rollout``."""

    key: str
    snapshot_ids: tuple[str, ...]
    evaluation_id: str | None = None
    items: tuple[dict, ...] = ()
    metrics: Mapping[str, float] = field(default_factory=dict)
    per_task_scores: Mapping[str, float] = field(default_factory=dict)
    primary_metric: str = "score"
    rl_dataset_ref: str | None = None
    report: EvalReport | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "snapshot_ids", tuple(self.snapshot_ids))
        object.__setattr__(self, "items", tuple(self.items))
        object.__setattr__(self, "metrics", MappingProxyType(dict(self.metrics)))
        object.__setattr__(self, "per_task_scores", MappingProxyType(dict(self.per_task_scores)))

    def primary_score(self) -> float:
        value = self.metrics.get(self.primary_metric)
        if value is not None:
            return float(value)
        if self.per_task_scores:
            return sum(self.per_task_scores.values()) / len(self.per_task_scores)
        return 0.0

    def hardest_task_ids(self, k: int, *, direction: str = "maximize") -> tuple[str, ...]:
        if k <= 0 or not self.per_task_scores:
            return ()
        sign = -1.0 if direction == "minimize" else 1.0
        ordered = sorted(self.per_task_scores.items(), key=lambda pair: (sign * pair[1], pair[0]))
        return tuple(task_id for task_id, _ in ordered[:k])

    def select_evidence(self, *, max_traces: int = 2, direction: str = "maximize") -> str:
        if max_traces <= 0 or not self.items:
            return ""
        sign = -1.0 if direction == "minimize" else 1.0
        scored = sorted(
            self.items,
            key=lambda item: sign * float((item.get("scores") or {}).get(self.primary_metric, 0.0)),
        )
        lines: list[str] = []
        for item in scored[:max_traces]:
            task_id = item.get("task_id", "")
            score = (item.get("scores") or {}).get(self.primary_metric, 0.0)
            feedback = item.get("public_feedback") or {}
            lines.append(f"task={task_id} score={score} feedback={feedback}")
        return "\n".join(lines)
