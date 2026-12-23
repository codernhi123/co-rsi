# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Fail-closed validation for decoded results, shared by all execution modes.

No validator changes a plan, substitutes a parent, executes an evaluation or
persists a decision. The kernel must stop an attempt when validation fails.
"""

from collections.abc import Sequence

from corsi.contracts.models import (
    CachedRollout,
    Decision,
    DiagnosisReport,
    DiagnosticFinding,
    EvalReport,
    EvaluationConditions,
    ParentSelection,
    RolloutPlan,
    Selection,
    VersionSummary,
)


class OperatorConfigurationError(ValueError):
    """Fix the run configuration before scheduling more attempts."""

    fatal = True


class InvalidOperatorOutput(ValueError):
    """An operator returned a structurally or semantically invalid result."""


class InvalidEvaluationResult(ValueError):
    """Formal results are incomplete, invalid or not comparable."""


class InvalidProbeRequest(ValueError):
    """A probe request falls outside the capability's granted scope."""


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _identifiers(value: object) -> bool:
    return isinstance(value, tuple) and all(_text(item) for item in value) and len(set(value)) == len(value)


def validate_selection(
    result: object, versions: Sequence[VersionSummary], *, count=None
) -> Selection | ParentSelection:
    if count is not None:
        eligible = {version.snapshot_id for version in versions}
        invalid_selection = "Select must return the requested eligible parents and rationales"
        if type(count) is not int or count < 1 or not isinstance(result, ParentSelection):
            raise InvalidOperatorOutput(invalid_selection)
        if not isinstance(result.parent_ids, tuple) or not isinstance(result.reasons, tuple):
            raise InvalidOperatorOutput(invalid_selection)
        if len(result.parent_ids) != count or len(result.reasons) != count:
            raise InvalidOperatorOutput(invalid_selection)
        if any(not _text(v) or v not in eligible for v in result.parent_ids) or any(
            not _text(v) for v in result.reasons
        ):
            raise InvalidOperatorOutput(invalid_selection)
        if len(set(result.parent_ids)) != min(count, len(eligible)):
            raise InvalidOperatorOutput("Use distinct parents when available; cover the eligible pool before repeating")
        return result
    if not isinstance(result, Selection) or not _text(result.parent_id):
        raise InvalidOperatorOutput("Select must return Selection with a nonempty parent_id")
    if result.parent_id not in {version.snapshot_id for version in versions}:
        raise InvalidOperatorOutput(f"Parent is not eligible: {result.parent_id}")
    return result


def validate_joint_diagnosis(result, branches):
    """Validate a joint comparison and one direction per immutable branch slot.

    The parent snapshot alone is insufficient: bootstrap slots may share it.
    Returns the parsed public plan; this function has no execution side effects.
    """
    import json

    if not isinstance(result, DiagnosisReport) or not isinstance(result.plan, str):
        raise InvalidOperatorOutput("Joint diagnosis requires a structured JSON plan")
    try:
        plan = json.loads(result.plan)
        if not isinstance(plan, dict) or set(plan) != {"format", "comparison", "directions"}:
            raise ValueError("Invalid joint comparison")
        if plan["format"] != "joint-diagnosis-v1" or not _text(plan["comparison"]):
            raise ValueError("Invalid joint comparison")
        if result.summary != plan["comparison"] or not isinstance(plan["directions"], list):
            raise ValueError("Invalid joint comparison")
        expected = {b["branch_slot"]: b["parent"] for b in branches}
        if len(expected) != len(branches) or len(plan["directions"]) != len(expected):
            raise ValueError("Incomplete branch coverage")
        seen = set()
        for row in plan["directions"]:
            invalid_direction = "Invalid branch direction or parent"
            fields = {
                "branch_slot",
                "parent_snapshot_id",
                "direction",
                "rationale",
                "verification_plan",
            }
            if not isinstance(row, dict) or set(row) != fields:
                raise ValueError(invalid_direction)
            slot = row["branch_slot"]
            if type(slot) is not int or slot in seen or slot not in expected:
                raise ValueError(invalid_direction)
            if row["parent_snapshot_id"] != expected[slot] or any(
                not _text(row[k]) for k in ("direction", "rationale", "verification_plan")
            ):
                raise ValueError(invalid_direction)
            seen.add(slot)
        # Identical parents need actual independent directions, not four copies.
        pairs = [(r["parent_snapshot_id"], " ".join(r["direction"].split()).casefold()) for r in plan["directions"]]
        if len(set(pairs)) != len(pairs):
            raise ValueError("Repeated parent slots require distinct directions")
        return plan
    except (ValueError, TypeError, KeyError) as exc:
        raise InvalidOperatorOutput(
            "Joint diagnosis must cover every slot with its assigned parent, direction, "
            "rationale and "
            "verification plan: " + str(exc)
        ) from exc


def validate_rollout_plan(
    result: object,
    *,
    parent_id: str,
    train_task_ids: tuple[str, ...],
    cached_results: Sequence[CachedRollout] = (),
) -> RolloutPlan:
    if not isinstance(result, RolloutPlan) or not _identifiers(result.task_ids):
        raise InvalidOperatorOutput("Rollout must return a plan with unique task identifiers")
    if not set(result.task_ids).issubset(train_task_ids):
        raise InvalidOperatorOutput("Rollout requested tasks outside the allowed Train set")
    if result.reuse_result_id is None:
        return result
    if not _text(result.reuse_result_id):
        raise InvalidOperatorOutput("Reuse result identifier must be a nonempty string")
    matches = [item for item in cached_results if item.result_id == result.reuse_result_id]
    if len(matches) != 1:
        raise InvalidOperatorOutput("Reuse result is not uniquely available")
    cached = matches[0]
    if cached.snapshot_id != parent_id or set(result.task_ids) != set(cached.task_ids):
        raise InvalidOperatorOutput("Reuse result does not cover this parent and requested tasks")
    return result


def validate_diagnosis(
    result: object,
    *,
    parent_id: str,
    task_ids: tuple[str, ...] | None = None,
    paths: tuple[str, ...] | None = None,
) -> DiagnosisReport:
    if not isinstance(result, DiagnosisReport) or not _text(result.summary):
        raise InvalidOperatorOutput("Diagnose must return a report with a nonempty summary")
    if result.plan is not None and not isinstance(result.plan, str):
        raise InvalidOperatorOutput("Diagnosis plan must be text when provided")
    if not _text(result.parent_snapshot_id) or result.parent_snapshot_id != parent_id:
        raise InvalidOperatorOutput("Diagnosis does not reference the selected parent")
    if not isinstance(result.findings, tuple):
        raise InvalidOperatorOutput("Diagnosis findings must be a tuple")
    for finding in result.findings:
        if not isinstance(finding, DiagnosticFinding) or not isinstance(finding.insufficient_evidence, str):
            raise InvalidOperatorOutput("Invalid structured finding")
        if not _text(finding.observation) or not _text(finding.hypothesis):
            raise InvalidOperatorOutput("Invalid structured finding")
        for references, allowed in (
            (finding.task_ids, task_ids),
            (finding.paths, paths),
            (finding.components, None),
        ):
            if not _identifiers(references) or (allowed is not None and not set(references) <= set(allowed)):
                raise InvalidOperatorOutput("Diagnosis references unavailable evidence")
    return result


def validate_optimize_result(result: object) -> None:
    if result is not None:
        raise InvalidOperatorOutput("Optimize must return None; actual changes come from the substrate")


def validate_decision(result: object) -> Decision:
    if not isinstance(result, Decision) or not isinstance(result.accepted, bool) or not _text(result.reason):
        raise InvalidOperatorOutput("Decision requires an explicit boolean and nonempty reason")
    return result


def validate_probe_request(
    snapshot_id: object,
    task_ids: object,
    *,
    allowed_snapshot_ids: tuple[str, ...],
    train_task_ids: tuple[str, ...],
) -> None:
    if not _text(snapshot_id) or snapshot_id not in allowed_snapshot_ids:
        raise InvalidProbeRequest("Probe snapshot is outside the granted parent/candidate scope")
    if not _identifiers(task_ids) or not set(task_ids).issubset(train_task_ids):
        raise InvalidProbeRequest("Probe requires unique identifiers from the allowed Train set")


def validate_evaluation(report: object, *, snapshot_id: str, conditions: EvaluationConditions) -> EvalReport:
    from corsi.contracts.evaluation import validate_report

    try:
        validate_report(report)
        if report["snapshot_id"] != snapshot_id:
            raise ValueError("Wrong snapshot")
        if report["conditions"] != conditions:
            raise ValueError("Incomparable conditions")
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise InvalidEvaluationResult(str(exc)) from exc
    return report


def validate_formal_evaluation(report, *, snapshot_id, split, conditions):
    """Check the declared comparison and recompute its aggregate from item scores."""
    from corsi.contracts.benchmark import aggregate_scores

    report = validate_evaluation(report, snapshot_id=snapshot_id, conditions=conditions)
    if split not in ("train", "val") or report["split"] != split or not report["complete"]:
        raise InvalidEvaluationResult("Formal selection requires a complete Train or Validation report")
    scores = [item["scores"] for item in report["items"]]
    if report["metrics"] != aggregate_scores(conditions["metrics"], scores):
        raise InvalidEvaluationResult("Formal evaluation aggregation differs from its items")
    return report


def validate_train_feedback(report: object, *, parent_id: str, conditions: EvaluationConditions) -> EvalReport:
    report = validate_evaluation(report, snapshot_id=parent_id, conditions=conditions)
    if report["split"] != "train":
        raise InvalidEvaluationResult("Rollout requires Train feedback")
    return report


def validate_gate_inputs(
    candidate: object,
    parent: object,
    *,
    candidate_id: str,
    parent_id: str,
    conditions: EvaluationConditions,
) -> tuple[EvalReport, EvalReport]:
    candidate = validate_evaluation(candidate, snapshot_id=candidate_id, conditions=conditions)
    parent = validate_evaluation(parent, snapshot_id=parent_id, conditions=conditions)
    if any(r["split"] != "val" or not r["complete"] for r in (candidate, parent)):
        raise InvalidEvaluationResult("Gate requires complete nonempty formal results")
    return candidate, parent


# Deprecated validation import.
