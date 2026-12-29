# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Harness^2 Blind Selector readonly operator: chooses anonymously among final deliverables."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, ClassVar, Literal

from corsi.algorithm.harness2 import prompt_templates
from corsi.algorithm.harness2.operators.diagnose._common import (
    invoke_checked_prompt,
    parse_select_response,
    prepare_session_payload,
    resolve_task_ids,
)
from corsi.algorithm.harness2.surface import check_text_for_grader_verdicts
from corsi.contracts.models import DiagnosisReport, DiagnosticFinding


class Harness2BlindSelector:
    """Extended readonly role serving Harness^2 Blind Select sessions."""

    permission: ClassVar[Literal["readonly"]] = "readonly"
    execution_mode: ClassVar[Literal["in_process", "subprocess"]] = "subprocess"
    writes_insights: ClassVar[bool] = False
    required_capabilities: ClassVar[tuple[str, ...]] = ("llm",)
    retry_safe = False
    train_only_context = True
    implementation_dependencies = (
        prompt_templates,
        check_text_for_grader_verdicts,
    )

    @staticmethod
    def run(request: dict[str, Any], ctx: Any) -> DiagnosisReport:
        if not isinstance(request, Mapping):
            raise TypeError(f"Unsupported request type for Harness2BlindSelector: {type(request).__name__}")
        parent = request.get("parent")
        rollout = request.get("rollout")
        raw_session = {k: v for k, v in request.items() if k not in ("parent", "rollout")}
        session = prepare_session_payload(
            parent,
            rollout,
            raw_session,
            default_max_evidence_chars=24000,
        )
        sys_prompt, user_prompt = prompt_templates.build_select_prompt(session)
        reply = invoke_checked_prompt(
            "select",
            sys_prompt,
            user_prompt,
            session,
            ctx,
            caller="Harness2BlindSelector",
        )
        parent_id = str(getattr(parent, "snapshot_id", None) or session.get("parent_snapshot_id") or "")
        task_ids = resolve_task_ids(session, rollout)
        valid_ids = set((session.get("candidates") or {}).keys())
        parsed_sel = parse_select_response(reply, valid_ids)
        summary = (
            f"[select] chosen={parsed_sel.get('chosen_id')}"
            if parsed_sel.get("ok")
            else f"[select] failed: {parsed_sel.get('error')}"
        )
        finding = DiagnosticFinding(
            observation=summary,
            hypothesis=str(parsed_sel.get("why") or "").strip() or summary,
            task_ids=task_ids,
            paths=(),
            components=("select",),
            insufficient_evidence="",
        )
        return DiagnosisReport(
            parent_snapshot_id=parent_id,
            summary=summary,
            findings=(finding,),
            plan=json.dumps(parsed_sel, ensure_ascii=False),
        )
