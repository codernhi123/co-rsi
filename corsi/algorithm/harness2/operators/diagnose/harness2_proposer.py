# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Harness^2 Proposer DiagnoseOperator: answer-free single-round harness edit proposal."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from corsi.algorithm.harness2 import prompt_templates
from corsi.algorithm.harness2.library_store import extract_label_free_rollout
from corsi.algorithm.harness2.operators.diagnose._common import (
    build_edit_report,
    invoke_checked_prompt,
    normalize_evidence_config,
    prepare_session_payload,
)
from corsi.algorithm.harness2.surface import check_text_for_grader_verdicts, normalize_rel_path
from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnoseInput, DiagnosisReport


class Harness2Proposer(DiagnoseOperator):
    """Managed DiagnoseOperator serving Harness^2 Propose sessions via standard DiagnoseInput."""

    implementation_dependencies = (
        prompt_templates,
        extract_label_free_rollout,
        check_text_for_grader_verdicts,
        normalize_rel_path,
    )
    retry_safe = False
    required_capabilities = ("model",)
    train_only_context = True

    @classmethod
    def normalize_config(cls, config: dict[str, Any] | None, *, base_dir: Any) -> dict[str, Any]:
        del base_dir
        return normalize_evidence_config(config)

    def __init__(self, *, max_evidence_chars: int = 24000):
        self.max_evidence_chars = int(max_evidence_chars)

    def run(self, request: DiagnoseInput, ctx: Any) -> DiagnosisReport:
        if not isinstance(request, DiagnoseInput):
            raise TypeError(f"Unsupported request type for Harness2Proposer: {type(request).__name__}")
        notes = dict(request.stage_notes) if isinstance(request.stage_notes, Mapping) else {}
        if request.focus_paths and not notes.get("editable_paths"):
            notes["editable_paths"] = tuple(request.focus_paths)
        return self._propose(request.parent, request.rollout, notes, ctx)

    def diagnose(self, parent: Any, rollout: Any, ctx: Any) -> DiagnosisReport:
        return self.run(DiagnoseInput(parent=parent, rollout=rollout), ctx)

    def _propose(self, parent: Any, rollout: Any, raw_session: Mapping[str, Any], ctx: Any) -> DiagnosisReport:
        ctx_cfg = getattr(ctx, "config", None) or {}
        default_budget = int(ctx_cfg.get("max_evidence_chars", self.max_evidence_chars))
        session = prepare_session_payload(
            parent,
            rollout,
            raw_session,
            default_max_evidence_chars=default_budget,
        )
        sys_prompt, user_prompt = prompt_templates.build_propose_prompt(session)
        reply = invoke_checked_prompt(
            "propose",
            sys_prompt,
            user_prompt,
            session,
            ctx,
            caller="Harness2Proposer",
        )
        return build_edit_report("propose", parent, rollout, session, reply)
