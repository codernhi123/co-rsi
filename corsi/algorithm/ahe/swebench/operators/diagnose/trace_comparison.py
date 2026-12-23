# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Compare the current JiuwenSwarm parent against a scored DSH Train reference."""

import json
from dataclasses import dataclass, fields, replace

from corsi.adapters.benchmark.swebench.trace import scored_trace
from corsi.algorithm.ahe.swebench.operators.diagnose.prompt_templates import (
    TRACE_COMPARISON_CORRECTION,
    TRACE_COMPARISON_INSTRUCTIONS,
    TRACE_COMPARISON_REFERENCE_EXAMPLE,
    TRACE_DIAGNOSIS_GUIDANCE,
)
from corsi.algorithm.ahe.swebench.operators.diagnose.trace_evidence import (
    TRACE_SIDES,
    excerpt_events,
    trace_event_count,
    trace_excerpt,
)
from corsi.contracts.evaluation import scored_task_execution_failure
from corsi.contracts.models import DiagnosticFinding
from corsi.contracts.trace_evidence import (
    tool_actions,
    trace_event_groups,
    trace_group_priority,
)
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.diagnose.component_rca import ComponentDiagnose, _context
from corsi.orchestration.operator.diagnose.structured_rca_diagnoser import StructuredRCADiagnoser
from corsi.orchestration.operator.diagnose.worker_prompt import invoke
from corsi.orchestration.worker_capability import within_worker_deadline

_PLAN_FORMAT = "swebench-trace-evidence-v1"
_REFERENCE_IDENTITY = ("run_id", "evaluation_id", "snapshot_id")


@dataclass(frozen=True)
class _TraceFinding(DiagnosticFinding):
    """Worker response shape before evidence validation and handoff."""

    trace_references: list[dict]


class _TraceEvidenceDiagnoser(StructuredRCADiagnoser):
    finding_type = _TraceFinding
    example_fields = {"trace_references": [TRACE_COMPARISON_REFERENCE_EXAMPLE]}
    guidance = TRACE_DIAGNOSIS_GUIDANCE
    method_instructions = TRACE_COMPARISON_INSTRUCTIONS

    def correct_invalid_diagnosis(self, ctx, data, error):
        if not within_worker_deadline():
            return None
        correction = TRACE_COMPARISON_CORRECTION.format(error=json.dumps(str(error)[:512], ensure_ascii=False))
        return invoke(
            ctx,
            "diagnosis-correction",
            self.prompt() + correction,
            data,
            finding_type=self.finding_type,
            example_fields=self.example_fields,
            guidance=self.guidance,
            effective_input_artifact="diagnosis-effective-input-correction",
        )

    @staticmethod
    def finalize(result, data):
        events = {}
        for pair in data["rollout"]["items"]:
            for side in TRACE_SIDES:
                if side not in pair:
                    continue
                excerpt = json.loads(pair[side]["events"])
                rows = excerpt_events(excerpt)
                for row in rows:
                    if "trace_index" in row:
                        events[pair["task_id"], pair["repetition"], side, row["trace_index"], row["phase"]] = row
        for index, finding in enumerate(result.findings, start=1):
            if not isinstance(finding.trace_references, list) or not finding.trace_references:
                raise InvalidOperatorOutput("Trace findings require structured trace references")
            for ref in finding.trace_references:
                if not isinstance(ref, dict):
                    raise InvalidOperatorOutput("Trace findings require structured trace references")
                if set(ref) != {"task_id", "repetition", "side", "trace_index", "phase", "observed"} or not (
                    all(isinstance(ref[key], str) for key in ("task_id", "side", "phase"))
                    and all(type(ref[key]) is int for key in ("repetition", "trace_index"))
                    and isinstance(ref["observed"], dict)
                    and ref["observed"]
                ):
                    raise InvalidOperatorOutput(f"Invalid structured trace reference in finding {index}")
                if ref["task_id"] not in finding.task_ids:
                    raise InvalidOperatorOutput(
                        f"Invalid structured trace reference in finding {index}: "
                        f"task {ref['task_id']!r} is absent from its task_ids"
                    )
                identity = tuple(ref[key] for key in ("task_id", "repetition", "side", "trace_index", "phase"))
                event = events.get(identity)
                if event is None:
                    raise InvalidOperatorOutput(
                        f"Trace observation does not match delivered evidence at {identity!r}: event was not delivered"
                    )
                mismatched = []
                for key, value in ref["observed"].items():
                    invalid_identity = key in ("trace_index", "phase") or key not in event
                    actual = event.get(key)
                    if invalid_identity or actual.__class__ is not value.__class__ or actual != value:
                        mismatched.append(key)
                if mismatched:
                    raise InvalidOperatorOutput(
                        f"Trace observation does not match delivered evidence at {identity!r}: "
                        f"invalid observed fields {mismatched!r}"
                    )
        findings = tuple(
            DiagnosticFinding(**{field.name: getattr(finding, field.name) for field in fields(DiagnosticFinding)})
            for finding in result.findings
        )
        evidence = [
            dict(finding=index, trace_references=finding.trace_references)
            for index, finding in enumerate(result.findings, start=1)
        ]
        plan = dict(format=_PLAN_FORMAT, evidence_by_finding=evidence)
        return replace(result, findings=findings, plan=json.dumps(plan, ensure_ascii=False))


def _prompt_trace(value, budget):
    source_events = value["events"]
    counts = value["call_counts"]
    exact = value["call_counts_exact"]
    event_count = value["event_count"]
    excerpt = trace_excerpt(
        source_events,
        budget,
        call_counts=counts,
        call_counts_exact=exact,
        event_count=event_count,
    )
    rows = excerpt_events(json.loads(excerpt))
    retained = sum("trace_index" in event for event in rows)
    known_count = trace_event_count(source_events) if event_count is None else event_count
    return dict(
        value,
        events=excerpt,
        call_counts=counts,
        call_counts_exact=exact,
        event_count=event_count,
        retained_events=retained,
        omitted_events=known_count - retained,
    )


class TraceComparisonDiagnose(ComponentDiagnose):
    """Operate on scored, identifiable trace pairs from the selected Train batch."""

    provided_plan_formats = (_PLAN_FORMAT,)

    implementation_dependencies = (
        ComponentDiagnose,
        _TraceEvidenceDiagnoser,
        scored_trace,
        tool_actions,
        trace_event_groups,
        trace_group_priority,
        trace_excerpt,
        _prompt_trace,
    )

    @classmethod
    def normalize_config(cls, config, *, base_dir, allowed_strategies=None):
        config = dict(config)
        reference = config.pop("reference", None)
        kwargs = {} if allowed_strategies is None else {"allowed_strategies": allowed_strategies}
        normalized = super().normalize_config(config, base_dir=base_dir, **kwargs)
        if reference is None:
            return dict(normalized, reference=None)
        if not isinstance(reference, dict) or set(reference) - {"historical_parent"} != {
            *_REFERENCE_IDENTITY,
            "items",
        }:
            raise ValueError("Expected an identified DSH Train reference")
        for key in _REFERENCE_IDENTITY:
            if not isinstance(reference[key], str) or not reference[key]:
                raise ValueError("Missing DSH reference identity: " + key)
        if not isinstance(reference["items"], list) or not reference["items"]:
            raise ValueError("Expected scored DSH Train reference items")
        if "historical_parent" in reference:
            history = reference["historical_parent"]
            invalid_history = "Expected an identified historical JiuwenSwarm Train reference"
            identity_fields = ("run_id", "evaluation_id", "snapshot_id")
            if not isinstance(history, dict) or set(history) != {*identity_fields, "items"}:
                raise ValueError(invalid_history)
            valid_identity = all(isinstance(history[key], str) and history[key] for key in identity_fields)
            if not valid_identity or not isinstance(history["items"], list) or not history["items"]:
                raise ValueError(invalid_history)
        return dict(normalized, reference=reference)

    def __init__(self, **config):
        super().__init__(**config)
        if config["reference"] is None:
            raise ValueError("Trace comparison requires a prepared DSH reference")
        reference = config["reference"]
        self.reference = {key: reference[key] for key in _REFERENCE_IDENTITY}
        self.historical = {}
        self.items = {}
        for item in reference["items"]:
            identity = (item["task_id"], item["repetition"])
            if identity in self.items or item["evidence"]["snapshot_id"] != self.reference["snapshot_id"]:
                raise ValueError("Duplicate or mismatched DSH reference item")
            self.items[identity] = item
        history = reference.get("historical_parent")
        if history is not None:
            for item in history["items"]:
                identity = (item["task_id"], item["repetition"])
                expected = self.items.get(identity)
                if identity in self.historical or expected is None:
                    raise ValueError("Historical JiuwenSwarm Train identity differs from the DSH pair")
                if (
                    item["content_id"] != expected["content_id"]
                    or item["evidence"]["snapshot_id"] != history["snapshot_id"]
                ):
                    raise ValueError("Historical JiuwenSwarm Train identity differs from the DSH pair")
                self.historical[identity] = dict(
                    item["evidence"], run_id=history["run_id"], evaluation_id=history["evaluation_id"]
                )
            if self.historical.keys() != self.items.keys():
                raise ValueError("Historical JiuwenSwarm Train evidence does not cover the DSH pairs")

    def diagnose(self, parent, rollout, ctx):
        mapping = self.mapping(parent.files)
        ctx.record("component-map", dict(parent=parent.snapshot_id, components=mapping))
        evidence = self.paired_evidence(parent, rollout, ctx)
        result = _TraceEvidenceDiagnoser(mapping).diagnose(
            parent,
            dict(split="train", snapshot_id=parent.snapshot_id, items=evidence),
            _context(ctx, mapping),
        )
        if any(not finding.task_ids for finding in result.findings):
            raise InvalidOperatorOutput("Each trace comparison finding must cite a Train pair")
        return result

    def paired_evidence(self, parent, rollout, ctx, *, task_budget=None):
        if rollout["split"] != "train" or rollout["snapshot_id"] != parent.snapshot_id:
            raise ValueError("Trace comparison requires the selected parent's Train rollout")
        conditions = rollout["conditions"]
        content_ids = dict(conditions["tasks"])
        evidence, missing = [], []
        skipped = {"skipped_model_call_budget": []}
        limit = self.policy["max_evidence_chars"]
        # Component Diagnose sends the whole batch at once. AHE supplies the
        # trace share of its separate request for each task.
        per_task = limit // max(1, len(rollout["items"])) if task_budget is None else min(limit, task_budget)
        sides_per_task = len(TRACE_SIDES) if self.historical else len(TRACE_SIDES) - 1
        budget = max(1, per_task // sides_per_task)
        primary_origin = rollout.get("archived_from", rollout)
        for item in rollout["items"]:
            task, repetition = item["task_id"], item["repetition"]
            content_id = content_ids.get(task)
            reference = self.items.get((task, repetition))
            reference_matches = reference is not None and reference["content_id"] == content_id
            if (
                reference_matches
                and item.get("score_source") == "failure"
                and scored_task_execution_failure(conditions, item)
            ):
                reason = item["failure_kind"]
                skipped.setdefault(f"skipped_{reason}", []).append(
                    dict(task_id=task, repetition=repetition, reason=reason)
                )
                continue
            jiuwen = scored_trace(item, backend="jiuwenswarm", content_id=content_id)
            if not reference_matches or not jiuwen:
                missing.append(dict(task_id=task, repetition=repetition, reason="missing_scored_pair"))
                continue
            dsh = dict(reference["evidence"])
            dsh.update(run_id=self.reference["run_id"], evaluation_id=self.reference["evaluation_id"])
            sides = dict(
                jiuwenswarm=dict(
                    jiuwen,
                    run_id=primary_origin["run_id"],
                    evaluation_id=primary_origin["evaluation_id"],
                    grade=dict(
                        evaluation_id=primary_origin["evaluation_id"],
                        task_id=task,
                        repetition=repetition,
                        resolved=jiuwen["resolved"],
                    ),
                ),
                dsh=dsh,
            )
            if self.historical:
                sides["historical_jiuwenswarm"] = self.historical[(task, repetition)]
            evidence.append(
                dict(
                    task_id=task,
                    content_id=content_id,
                    repetition=repetition,
                    **{name: _prompt_trace(value, budget) for name, value in sides.items()},
                )
            )
        ctx.record(
            "trajectory-pairs",
            dict(reference=self.reference, pairs=evidence, missing=missing, **skipped),
        )
        if missing or not evidence:
            raise ValueError("Train batch lacks complete scored trace pairs")
        return evidence
