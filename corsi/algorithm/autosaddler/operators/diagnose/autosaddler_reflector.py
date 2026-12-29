# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AutoSaddler Reflector readonly operator extracting durable lessons from before/after traces."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any, ClassVar, Literal

from corsi.algorithm.autosaddler import prompt_templates
from corsi.algorithm.autosaddler.operators.diagnose._llm import (
    invoke_validated_json,
    normalize_token,
)
from corsi.contracts.models import DiagnosisReport, OperatorContext
from corsi.orchestration.operator.shared.evidence import format_train_before_after_evidence
from corsi.substrate.configuration import fields, integer

_VALID_LESSON_ATTRIBUTIONS = frozenset(
    {"true_fix", "true_regression", "stochastic", "uncertain", "insufficient", "generalization"}
)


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
        attribution = normalize_token(item.get("attribution") or "uncertain")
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


class AutoSaddlerReflector:
    """Managed readonly operator extracting durable lessons from before/after Train rollouts."""

    permission: ClassVar[Literal["readonly"]] = "readonly"
    execution_mode: ClassVar[Literal["in_process", "subprocess"]] = "subprocess"
    writes_insights: ClassVar[bool] = False
    required_capabilities: ClassVar[tuple[str, ...]] = ("llm",)
    implementation_dependencies = (
        prompt_templates,
        format_train_before_after_evidence,
    )
    retry_safe = False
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

    def run(self, request: Any, ctx: OperatorContext) -> DiagnosisReport:
        req = request if isinstance(request, dict) else {}
        parent = req.get("parent")
        parent_snapshot_id = str(getattr(parent, "snapshot_id", "") or req.get("parent_snapshot_id") or "")
        rollout = req.get("rollout")
        retries = int(
            req["session_retries"]
            if req.get("session_retries") is not None
            else self.session_retries
        )
        train_case_ids = list(req.get("train_case_ids") or ())
        before_rollout = req.get("before_rollout")
        after_rollout = req.get("after_rollout")
        if not isinstance(after_rollout, Mapping) and isinstance(rollout, Mapping) and rollout.get("items"):
            after_rollout = rollout
        if isinstance(before_rollout, Mapping) or isinstance(after_rollout, Mapping):
            max_chars = int(
                req["max_evidence_chars"]
                if req.get("max_evidence_chars") is not None
                else self.max_evidence_chars
            )
            before_after_evidence = format_train_before_after_evidence(
                before_rollout if isinstance(before_rollout, Mapping) else {"items": []},
                after_rollout if isinstance(after_rollout, Mapping) else {"items": []},
                metric=str(req.get("primary_metric") or "score"),
                case_outcomes=dict(req.get("case_outcomes") or {}),
                max_trace_chars=int(req.get("max_trace_chars") or 3000),
                max_total_chars=max(2000, max_chars // 2),
            )
        else:
            before_after_evidence = str(req.get("before_after_evidence") or "")

        user_msg = prompt_templates.build_reflect_user_prompt(
            iteration=int(req.get("iteration") or 0),
            patch_phase=str(req.get("patch_phase") or "capability"),
            parent_cid=str(req.get("parent_cid") or "C0"),
            child_cid=str(req.get("child_cid") or "C1"),
            train_case_ids=train_case_ids,
            before_score=float(req.get("before_score") or 0.0),
            after_score=float(req.get("after_score") or 0.0),
            accepted=bool(req.get("accepted", False)),
            acceptance_reason=str(req.get("acceptance_reason") or ""),
            case_outcomes=dict(req.get("case_outcomes") or {}),
            parent_dev_score=req.get("parent_dev_score"),
            child_dev_score=req.get("child_dev_score"),
            diagnosis=str(req.get("diagnosis") or ""),
            intent=str(req.get("intent") or ""),
            changed_units=list(req.get("changed_units") or ()),
            diff_text=str(req.get("diff_text") or ""),
            before_after_evidence=before_after_evidence,
            history_summary=str(req.get("history_summary") or ""),
        )
        validated = invoke_validated_json(
            ctx,
            "autosaddler-reflect",
            prompt_templates.REFLECT_SYSTEM_PROMPT,
            user_msg,
            max_attempts=retries + 1,
            validator=lambda obj: _validate_reflect_output(obj, train_case_ids=train_case_ids),
        )
        return DiagnosisReport(
            parent_snapshot_id=parent_snapshot_id,
            summary=f"Extracted {len(validated.get('lessons', []))} durable reflection lesson(s).",
            findings=(),
            plan=json.dumps(validated, ensure_ascii=False),
        )
