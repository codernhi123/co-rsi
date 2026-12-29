# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Harness^2 Reflector readonly operator: distills domain experience entries from task records."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, ClassVar, Literal

from corsi.algorithm.harness2 import prompt_templates
from corsi.algorithm.harness2.library_store import extract_label_free_rollout
from corsi.algorithm.harness2.operators.diagnose._common import (
    invoke_checked_prompt,
    normalize_evidence_config,
    parse_reflect_response,
    prepare_session_payload,
    resolve_task_ids,
)
from corsi.algorithm.harness2.surface import check_text_for_grader_verdicts
from corsi.contracts.models import DiagnosisReport, DiagnosticFinding


class Harness2Reflector:
    """Extended readonly role serving Harness^2 Experience Reflect sessions."""

    permission: ClassVar[Literal["readonly"]] = "readonly"
    execution_mode: ClassVar[Literal["in_process", "subprocess"]] = "subprocess"
    writes_insights: ClassVar[bool] = False
    required_capabilities: ClassVar[tuple[str, ...]] = ("llm",)
    retry_safe = False
    train_only_context = True
    implementation_dependencies = (
        prompt_templates,
        extract_label_free_rollout,
        check_text_for_grader_verdicts,
    )

    @classmethod
    def normalize_config(cls, config: dict[str, Any] | None, *, base_dir: Any) -> dict[str, Any]:
        del base_dir
        return normalize_evidence_config(config)

    def __init__(self, *, max_evidence_chars: int = 24000):
        self.max_evidence_chars = int(max_evidence_chars)

    def run(self, request: dict[str, Any], ctx: Any) -> DiagnosisReport:
        if not isinstance(request, Mapping):
            raise TypeError(f"Unsupported request type for Harness2Reflector: {type(request).__name__}")
        parent = request.get("parent")
        rollout = request.get("rollout")
        raw_session = {k: v for k, v in request.items() if k not in ("parent", "rollout")}
        ctx_cfg = getattr(ctx, "config", None) or {}
        default_budget = int(ctx_cfg.get("max_evidence_chars", self.max_evidence_chars))
        session = prepare_session_payload(
            parent,
            rollout,
            raw_session,
            default_max_evidence_chars=default_budget,
        )
        sys_prompt, user_prompt = prompt_templates.build_reflect_prompt(session)
        reply = invoke_checked_prompt(
            "reflect",
            sys_prompt,
            user_prompt,
            session,
            ctx,
            caller="Harness2Reflector",
        )
        parent_id = str(getattr(parent, "snapshot_id", None) or session.get("parent_snapshot_id") or "")
        task_ids = resolve_task_ids(session, rollout)
        parsed_ref = parse_reflect_response(reply)
        summary = (
            "[reflect] NO_ENTRY"
            if parsed_ref.get("no_entry")
            else f"[reflect] lesson={str((parsed_ref.get('experience') or {}).get('cue', ''))[:200]}"
        )
        finding = DiagnosticFinding(
            observation=summary,
            hypothesis=str(parsed_ref.get("edits") or "").strip()[:600] or summary,
            task_ids=task_ids,
            paths=(),
            components=("reflect",),
            insufficient_evidence="NO_ENTRY" if parsed_ref.get("no_entry") else "",
        )
        return DiagnosisReport(
            parent_snapshot_id=parent_id,
            summary=summary,
            findings=(finding,),
            plan=json.dumps(parsed_ref, ensure_ascii=False),
        )
