# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AutoSaddler Diagnoser DiagnoseOperator for causal trace-grounded patch planning."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from corsi.algorithm.autosaddler import prompt_templates
from corsi.algorithm.autosaddler.operators.diagnose._llm import (
    format_visible_files,
    invoke_validated_json,
    normalize_token,
)
from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnoseInput, DiagnosisReport, DiagnosticFinding
from corsi.orchestration.operator.shared.evidence import format_train_report_evidence
from corsi.substrate.configuration import fields, integer

_VALID_PATCH_CATEGORIES = frozenset({"prompt", "tool", "middleware"})
_VALID_PATCH_SUBTYPES = frozenset(
    {
        "prompt_rule_addition",
        "prompt_rule_modification",
        "new_tool_addition",
        "argument_modification",
        "implementation_fix",
        "tool_description_fix",
        "pre_tool_use_hook",
        "infrastructure_change",
        "agent_loop_logic_change",
    }
)


def _validate_diagnose_output(
    payload: Mapping[str, Any],
    *,
    train_case_ids: Sequence[str],
) -> tuple[dict[str, Any] | None, str | None]:
    for required_key in ("intent", "diagnosis", "expected_effect", "edit_plan"):
        val = payload.get(required_key)
        if not isinstance(val, str) or not val.strip():
            return None, f"{required_key} must be a nonempty string"

    category = normalize_token(payload.get("patch_category"))
    if category not in _VALID_PATCH_CATEGORIES:
        return None, f"patch_category must be one of {sorted(_VALID_PATCH_CATEGORIES)}"

    subtype = normalize_token(payload.get("patch_subtype"))
    if subtype not in _VALID_PATCH_SUBTYPES:
        return None, f"patch_subtype must be one of {sorted(_VALID_PATCH_SUBTYPES)}"

    raw_targets = payload.get("target_case_ids")
    allowed_cases = set(train_case_ids)
    if not isinstance(raw_targets, list) or any(not isinstance(cid, str) for cid in raw_targets):
        return None, "target_case_ids must be a list of training case IDs"
    unknown = [cid for cid in raw_targets if cid not in allowed_cases]
    if unknown:
        return None, f"target_case_ids contains non-training case IDs: {unknown}"

    return {
        "intent": str(payload.get("intent", "")).strip(),
        "diagnosis": str(payload.get("diagnosis", "")).strip(),
        "expected_effect": str(payload.get("expected_effect", "")).strip(),
        "patch_category": category,
        "patch_subtype": subtype,
        "target_case_ids": list(dict.fromkeys(raw_targets)),
        "edit_plan": str(payload.get("edit_plan", "")).strip(),
    }, None


def _format_diagnosis_summary(
    validated: Mapping[str, Any],
    *,
    patch_phase: str,
    enforce_steering_scope: bool,
    steering_forbidden_extensions: Sequence[str],
    editable_paths: Sequence[str],
) -> str:
    boundary_note = ""
    if patch_phase == "steering" and enforce_steering_scope:
        boundary_note = (
            f"\n- Steering Scope Boundary: DO NOT edit files ending in {list(steering_forbidden_extensions)}."
        )
    return (
        f"## AutoSaddler Structured Diagnosis & Intervention Plan\n"
        f"- Patch Phase: {patch_phase}\n"
        f"- Category / Subtype: {validated.get('patch_category')} / {validated.get('patch_subtype')}\n"
        f"- Target Training Cases: {json.dumps(validated.get('target_case_ids', []))}\n"
        f"- Editable Scope Paths: {json.dumps(list(editable_paths))}{boundary_note}\n\n"
        f"### Intent\n{validated.get('intent', '')}\n\n"
        f"### Root-Cause Diagnosis\n{validated.get('diagnosis', '')}\n\n"
        f"### Expected Effect\n{validated.get('expected_effect', '')}\n\n"
        f"### Concrete Edit Plan\n{validated.get('edit_plan', '')}\n"
    )


class AutoSaddlerDiagnoser(DiagnoseOperator):
    """Managed DiagnoseOperator for AutoSaddler trace-grounded causal diagnosis."""

    implementation_dependencies = (
        prompt_templates,
        format_train_report_evidence,
    )
    retry_safe = False
    required_capabilities = ("model",)
    train_only_context = True

    @classmethod
    def normalize_config(cls, config: dict[str, Any] | None, *, base_dir: Any) -> dict[str, Any]:
        del base_dir
        cfg = fields(config, {"max_evidence_chars": 24000, "session_retries": 2})
        integer(cfg.get("max_evidence_chars"), "max_evidence_chars", 1000)
        integer(cfg.get("session_retries"), "session_retries", 0)
        return cfg

    def __init__(self, max_evidence_chars: int = 24000, session_retries: int = 2) -> None:
        self.max_evidence_chars = int(max_evidence_chars)
        self.session_retries = int(session_retries)

    def diagnose(self, parent: Any, rollout: Any, ctx: Any) -> DiagnosisReport:
        return self.run(DiagnoseInput(parent=parent, rollout=rollout), ctx)

    def run(self, request: DiagnoseInput, ctx: Any) -> DiagnosisReport:
        if not isinstance(request, DiagnoseInput):
            raise TypeError(f"AutoSaddlerDiagnoser requires DiagnoseInput, got {type(request).__name__}")
        parent = request.parent
        rollout = request.rollout
        notes: Mapping[str, Any] = request.stage_notes if isinstance(request.stage_notes, Mapping) else {}
        cfg: Mapping[str, Any] = getattr(ctx, "config", None) or {}

        def _get(key: str, default: Any = None) -> Any:
            if key in notes and notes[key] is not None:
                return notes[key]
            if key in cfg and cfg[key] is not None:
                return cfg[key]
            return default

        retries = int(_get("session_retries", self.session_retries))
        max_attempts = retries + 1
        max_chars = int(_get("max_evidence_chars", self.max_evidence_chars))
        max_trace_chars = int(_get("max_trace_chars", 3000))
        metric = str(_get("primary_metric", "score"))
        train_case_ids = list(_get("train_case_ids", ()))
        patch_phase = str(_get("patch_phase", "capability"))
        editable_paths = list(_get("editable_paths", ()))
        enforce_steering = bool(_get("enforce_steering_scope", False))
        forbidden_exts = list(_get("steering_forbidden_extensions", (".py",)))
        visible_files = format_visible_files(parent, max_chars=max(2000, max_chars // 2))
        if isinstance(rollout, Mapping) and rollout.get("items"):
            train_before_evidence = format_train_report_evidence(
                rollout,
                metric=metric,
                max_trace_chars=max_trace_chars,
                max_total_chars=max(2000, max_chars // 2),
            )
        else:
            train_before_evidence = str(_get("train_before_evidence", ""))

        user_msg = prompt_templates.build_diagnose_patch_user_prompt(
            iteration=int(_get("iteration", 0)),
            patch_phase=patch_phase,
            parent_cid=str(_get("parent_cid", "C0")),
            selection_parent_ids=list(_get("selection_parent_ids", ("C0",))),
            component_sources=dict(_get("component_sources", {})),
            train_case_ids=train_case_ids,
            train_before_evidence=train_before_evidence,
            visible_files=visible_files,
            editable_paths=editable_paths,
            history_summary=str(_get("history_summary", "")),
            enforce_steering_scope=enforce_steering,
            steering_forbidden_extensions=forbidden_exts,
        )
        validated = invoke_validated_json(
            ctx,
            "autosaddler-diagnose",
            prompt_templates.DIAGNOSE_PATCH_SYSTEM_PROMPT,
            user_msg,
            max_attempts=max_attempts,
            validator=lambda obj: _validate_diagnose_output(obj, train_case_ids=train_case_ids),
        )
        plan_payload = {
            "mode": "patch",
            "patch_phase": patch_phase,
            **validated,
        }
        summary = _format_diagnosis_summary(
            validated,
            patch_phase=patch_phase,
            enforce_steering_scope=enforce_steering,
            steering_forbidden_extensions=forbidden_exts,
            editable_paths=editable_paths,
        )
        findings = (
            DiagnosticFinding(
                observation=str(validated.get("intent") or ""),
                hypothesis=str(validated.get("diagnosis") or ""),
                task_ids=tuple(validated.get("target_case_ids") or ()),
                paths=(),
                components=(str(validated.get("patch_category") or "harness"),),
                insufficient_evidence="",
            ),
        )
        return DiagnosisReport(
            parent_snapshot_id=str(getattr(parent, "snapshot_id", "")),
            summary=summary,
            findings=findings,
            plan=json.dumps(plan_payload, ensure_ascii=False),
        )
