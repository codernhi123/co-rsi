# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AutoSaddler Analyst DiagnoseOperator: Evolution selection, Diagnosis-Patch analysis, and Reflection."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnosisReport, DiagnosticFinding
from corsi.orchestration.worker_capability import invoke_worker
from corsi.substrate.configuration import fields, integer
from library.algorithms.autosaddler import prompt_templates
from library.common.operators._shared.evidence import (
    format_train_before_after_evidence,
    format_train_report_evidence,
)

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
_VALID_LESSON_ATTRIBUTIONS = frozenset(
    {"true_fix", "true_regression", "stochastic", "uncertain", "insufficient", "generalization"}
)
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)


def _format_visible_files(parent: Any, max_chars: int) -> str:
    sections: list[str] = []
    used = 0
    files = getattr(parent, "files", {}) or {}
    for path, entry in sorted(files.items()):
        raw = entry.content if hasattr(entry, "content") else entry
        if not isinstance(raw, bytes):
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        block = f"### {path}\n```\n{text}\n```"
        remaining = max_chars - used
        if remaining <= 0:
            break
        if len(block) > remaining:
            block = block[:remaining] + "\n...[truncated]"
        sections.append(block)
        used += len(block)
    return "\n\n".join(sections) if sections else "(no UTF-8 visible files)"


def _parse_json_object(reply: Any) -> dict[str, Any] | None:
    if isinstance(reply, dict):
        return reply
    raw = str(reply or "").strip()
    if not raw:
        return None
    fenced = _FENCED_JSON_RE.findall(raw)
    candidates = [*reversed(fenced), raw]
    decoder = json.JSONDecoder()
    for chunk in candidates:
        trimmed = chunk.strip()
        try:
            parsed = json.loads(trimmed)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pos = trimmed.find("{")
            if pos != -1:
                try:
                    parsed, _ = decoder.raw_decode(trimmed, pos)
                    if isinstance(parsed, dict):
                        return parsed
                except json.JSONDecodeError:
                    continue
    return None


def _invoke_text(ctx: Any, name: str, system_prompt: str, user_message: str) -> str:
    if ctx.record is None or (ctx.model is None and ctx.ask is None):
        raise ValueError("AutoSaddlerAnalyst requires managed model and artifact capabilities")
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_message},
    ]
    ctx.record(f"{name}-input", {"messages": messages})
    if ctx.model is not None:
        output, _ = invoke_worker(
            ctx,
            f"{name}-response",
            messages=messages,
            error_artifact=f"{name}-error",
        )
        return str(output)
    raw = ctx.ask(f"{system_prompt}\n\n{user_message}")
    text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
    ctx.record(f"{name}-response", {"content": text})
    return text


def _validate_evolve_output(
    payload: Mapping[str, Any],
    *,
    allowed_candidate_ids: Sequence[str],
    component_source_options: Mapping[str, Sequence[str]],
    enable_composition: bool,
) -> tuple[dict[str, Any] | None, str | None]:
    allowed_set = set(allowed_candidate_ids)
    raw_parents = payload.get("parent_ids")
    if (
        not isinstance(raw_parents, list)
        or not raw_parents
        or any(not isinstance(item, str) or not item for item in raw_parents)
    ):
        return None, "parent_ids must be a nonempty list of candidate IDs"
    if len(set(raw_parents)) != len(raw_parents):
        return None, "parent_ids must contain unique candidate IDs"
    unknown_parents = [cid for cid in raw_parents if cid not in allowed_set]
    if unknown_parents:
        return None, f"parent_ids contains unknown or non-accepted candidates: {unknown_parents}"

    raw_sources = payload.get("component_sources", {})
    if not isinstance(raw_sources, Mapping):
        return None, "component_sources must be a JSON object"
    cleaned_sources: dict[str, str] = {}
    base_parent = raw_parents[0]
    for unit, source_id in raw_sources.items():
        bad_unit = not isinstance(unit, str) or not unit
        bad_source = not isinstance(source_id, str) or not source_id
        if bad_unit or bad_source:
            return None, "component_sources must map nonempty unit paths to candidate IDs"
        if source_id == base_parent:
            continue
        if not enable_composition:
            return None, "composition is disabled; component_sources must be empty"
        allowed_for_unit = component_source_options.get(unit)
        if not allowed_for_unit or source_id not in allowed_for_unit:
            return None, f"component_sources[{unit!r}]={source_id!r} is not in selectable component_source_options"
        cleaned_sources[unit] = source_id

    extra_sources = set(cleaned_sources.values())
    if any(src not in raw_parents for src in extra_sources):
        return None, "every composition source in component_sources must appear in parent_ids"
    if set(raw_parents[1:]) != extra_sources:
        return None, "every additional parent in parent_ids[1:] must supply at least one unit in component_sources"

    rationale = payload.get("rationale")
    if not isinstance(rationale, str) or not rationale.strip():
        return None, "rationale must be a nonempty string"

    return {
        "parent_ids": list(raw_parents),
        "component_sources": cleaned_sources,
        "rationale": rationale.strip(),
    }, None


def _normalize_token(raw: Any) -> str:
    return re.sub(r"[\s\-]+", "_", str(raw or "").strip().lower())


def _validate_diagnose_output(
    payload: Mapping[str, Any],
    *,
    train_case_ids: Sequence[str],
) -> tuple[dict[str, Any] | None, str | None]:
    for required_key in ("intent", "diagnosis", "expected_effect", "edit_plan"):
        val = payload.get(required_key)
        if not isinstance(val, str) or not val.strip():
            return None, f"{required_key} must be a nonempty string"

    category = _normalize_token(payload.get("patch_category"))
    if category not in _VALID_PATCH_CATEGORIES:
        return None, f"patch_category must be one of {sorted(_VALID_PATCH_CATEGORIES)}"

    subtype = _normalize_token(payload.get("patch_subtype"))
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


def _validate_reflect_output(
    payload: Mapping[str, Any],
    *,
    train_case_ids: Sequence[str],
) -> tuple[dict[str, Any] | None, str | None]:
    raw_lessons = payload.get("lessons")
    if not isinstance(raw_lessons, list):
        return None, "lessons must be a JSON array"
    allowed_cases = set(train_case_ids)
    cleaned: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_lessons):
        if not isinstance(item, Mapping):
            return None, f"lessons[{idx}] must be an object"
        scope = str(item.get("scope") or "").strip()
        statement = str(item.get("statement") or "").strip()
        if not scope or not statement:
            return None, f"lessons[{idx}] requires nonempty scope and statement"
        ev = item.get("evidence_case_ids")
        if not isinstance(ev, list) or any(not isinstance(cid, str) for cid in ev):
            return None, f"lessons[{idx}].evidence_case_ids must be a list of strings"
        unknown = [cid for cid in ev if cid not in allowed_cases]
        if unknown:
            return None, f"lessons[{idx}].evidence_case_ids contains non-training case IDs: {unknown}"
        attribution = _normalize_token(item.get("attribution") or "uncertain")
        if attribution not in _VALID_LESSON_ATTRIBUTIONS:
            attribution = "uncertain"
        cleaned.append(
            {
                "scope": scope,
                "attribution": attribution,
                "statement": statement,
                "evidence_case_ids": list(dict.fromkeys(ev)),
            }
        )
    return {"lessons": cleaned}, None


def _invoke_validated_json(
    ctx: Any,
    name: str,
    system_prompt: str,
    user_message: str,
    *,
    max_attempts: int,
    validator: Any,
) -> dict[str, Any]:
    last_error = "invalid JSON response"
    for attempt_idx in range(max(1, max_attempts)):
        call_name = name if attempt_idx == 0 else f"{name}-retry-{attempt_idx}"
        prompt = (
            user_message
            if attempt_idx == 0
            else (
                user_message
                + f"\n\n[FORMAT CORRECTION] Previous response failed validation: {last_error}. "
                "Return ONLY one valid JSON object matching the exact schema."
            )
        )
        reply = _invoke_text(ctx, call_name, system_prompt, prompt)
        parsed = _parse_json_object(reply)
        if parsed is None:
            last_error = "response did not contain a valid JSON object"
            continue
        validated, error = validator(parsed)
        if validated is not None and error is None:
            return validated
        last_error = error or "schema validation failed"
    raise ValueError(f"{name} failed after {max(1, max_attempts)} attempt(s): {last_error}")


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


class AutoSaddlerAnalyst(DiagnoseOperator):
    """Managed DiagnoseOperator serving AutoSaddler's evolve, diagnose_patch, and reflect sessions."""

    implementation_dependencies = (
        prompt_templates,
        format_train_report_evidence,
        format_train_before_after_evidence,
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
        inputs = dict(getattr(ctx, "inputs", None) or {})
        mode = str(inputs.get("autosaddler_mode") or "diagnose_patch")
        retries = int(inputs.get("session_retries", self.session_retries))
        max_attempts = retries + 1

        if mode == "evolve":
            return self._run_evolve(parent, inputs, ctx, max_attempts=max_attempts)
        if mode == "reflect":
            return self._run_reflect(parent, rollout, inputs, ctx, max_attempts=max_attempts)
        if mode == "diagnose_patch":
            return self._run_diagnose_patch(parent, rollout, inputs, ctx, max_attempts=max_attempts)
        raise ValueError(f"Unsupported autosaddler_mode: {mode!r}")

    @staticmethod
    def _run_evolve(parent: Any, inputs: Mapping[str, Any], ctx: Any, *, max_attempts: int) -> DiagnosisReport:
        accepted_ids = list(inputs.get("accepted_candidate_ids") or ())
        comp_options = dict(inputs.get("component_source_options") or {})
        enable_comp = bool(inputs.get("enable_composition", True))
        user_msg = prompt_templates.build_evolve_user_prompt(
            iteration=int(inputs.get("iteration", 0)),
            patch_phase=str(inputs.get("patch_phase") or "capability"),
            accepted_candidate_ids=accepted_ids,
            component_source_options=comp_options,
            train_case_ids=list(inputs.get("train_case_ids") or ()),
            history_summary=str(inputs.get("history_summary") or ""),
            enable_composition=enable_comp,
        )
        validated = _invoke_validated_json(
            ctx,
            "autosaddler-evolve",
            prompt_templates.EVOLVE_SYSTEM_PROMPT,
            user_msg,
            max_attempts=max_attempts,
            validator=lambda obj: _validate_evolve_output(
                obj,
                allowed_candidate_ids=accepted_ids,
                component_source_options=comp_options,
                enable_composition=enable_comp,
            ),
        )
        return DiagnosisReport(
            parent_snapshot_id=str(getattr(parent, "snapshot_id", "")),
            summary=str(validated.get("rationale") or ""),
            findings=(),
            plan=json.dumps(validated, ensure_ascii=False),
        )

    def _run_diagnose_patch(
        self,
        parent: Any,
        rollout: Any,
        inputs: Mapping[str, Any],
        ctx: Any,
        *,
        max_attempts: int,
    ) -> DiagnosisReport:
        max_chars = int(inputs.get("max_evidence_chars", self.max_evidence_chars))
        max_trace_chars = int(inputs.get("max_trace_chars", 3000))
        metric = str(inputs.get("primary_metric") or "score")
        train_case_ids = list(inputs.get("train_case_ids") or ())
        patch_phase = str(inputs.get("patch_phase") or "capability")
        editable_paths = list(inputs.get("editable_paths") or ())
        enforce_steering = bool(inputs.get("enforce_steering_scope", False))
        forbidden_exts = list(inputs.get("steering_forbidden_extensions") or (".py",))
        visible_files = _format_visible_files(parent, max_chars=max(2000, max_chars // 2))
        if isinstance(rollout, Mapping) and rollout.get("items"):
            train_before_evidence = format_train_report_evidence(
                rollout,
                metric=metric,
                max_trace_chars=max_trace_chars,
                max_total_chars=max(2000, max_chars // 2),
            )
        else:
            train_before_evidence = str(inputs.get("train_before_evidence") or "")

        user_msg = prompt_templates.build_diagnose_patch_user_prompt(
            iteration=int(inputs.get("iteration", 0)),
            patch_phase=patch_phase,
            parent_cid=str(inputs.get("parent_cid") or "C0"),
            selection_parent_ids=list(inputs.get("selection_parent_ids") or ("C0",)),
            component_sources=dict(inputs.get("component_sources") or {}),
            train_case_ids=train_case_ids,
            train_before_evidence=train_before_evidence,
            visible_files=visible_files,
            editable_paths=editable_paths,
            history_summary=str(inputs.get("history_summary") or ""),
            enforce_steering_scope=enforce_steering,
            steering_forbidden_extensions=forbidden_exts,
        )
        validated = _invoke_validated_json(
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

    def _run_reflect(
        self,
        parent: Any,
        rollout: Any,
        inputs: Mapping[str, Any],
        ctx: Any,
        *,
        max_attempts: int,
    ) -> DiagnosisReport:
        train_case_ids = list(inputs.get("train_case_ids") or ())
        before_rollout = inputs.get("before_rollout")
        after_rollout = inputs.get("after_rollout")
        if not isinstance(after_rollout, Mapping) and isinstance(rollout, Mapping) and rollout.get("items"):
            after_rollout = rollout
        if isinstance(before_rollout, Mapping) or isinstance(after_rollout, Mapping):
            max_chars = int(inputs.get("max_evidence_chars", self.max_evidence_chars))
            before_after_evidence = format_train_before_after_evidence(
                before_rollout if isinstance(before_rollout, Mapping) else {"items": []},
                after_rollout if isinstance(after_rollout, Mapping) else {"items": []},
                metric=str(inputs.get("primary_metric") or "score"),
                case_outcomes=dict(inputs.get("case_outcomes") or {}),
                max_trace_chars=int(inputs.get("max_trace_chars", 3000)),
                max_total_chars=max(2000, max_chars // 2),
            )
        else:
            before_after_evidence = str(inputs.get("before_after_evidence") or "")

        user_msg = prompt_templates.build_reflect_user_prompt(
            iteration=int(inputs.get("iteration", 0)),
            patch_phase=str(inputs.get("patch_phase") or "capability"),
            parent_cid=str(inputs.get("parent_cid") or "C0"),
            child_cid=str(inputs.get("child_cid") or "C1"),
            train_case_ids=train_case_ids,
            before_score=float(inputs.get("before_score", 0.0)),
            after_score=float(inputs.get("after_score", 0.0)),
            accepted=bool(inputs.get("accepted", False)),
            acceptance_reason=str(inputs.get("acceptance_reason") or ""),
            case_outcomes=dict(inputs.get("case_outcomes") or {}),
            parent_dev_score=inputs.get("parent_dev_score"),
            child_dev_score=inputs.get("child_dev_score"),
            diagnosis=str(inputs.get("diagnosis") or ""),
            intent=str(inputs.get("intent") or ""),
            changed_units=list(inputs.get("changed_units") or ()),
            diff_text=str(inputs.get("diff_text") or ""),
            before_after_evidence=before_after_evidence,
            history_summary=str(inputs.get("history_summary") or ""),
        )
        validated = _invoke_validated_json(
            ctx,
            "autosaddler-reflect",
            prompt_templates.REFLECT_SYSTEM_PROMPT,
            user_msg,
            max_attempts=max_attempts,
            validator=lambda obj: _validate_reflect_output(obj, train_case_ids=train_case_ids),
        )
        return DiagnosisReport(
            parent_snapshot_id=str(getattr(parent, "snapshot_id", "")),
            summary=f"Extracted {len(validated.get('lessons', []))} durable reflection lesson(s).",
            findings=(),
            plan=json.dumps(validated, ensure_ascii=False),
        )
