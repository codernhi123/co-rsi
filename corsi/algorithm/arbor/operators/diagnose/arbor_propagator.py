# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Arbor Propagator readonly operator synthesizing child insights into ancestor nodes."""

from __future__ import annotations

from typing import Any, ClassVar, Literal

from corsi.algorithm.arbor import prompt_templates
from corsi.algorithm.arbor.operators.diagnose._llm import invoke_text
from corsi.contracts.models import DiagnosisReport, OperatorContext


class ArborPropagator:
    """Synthesize completed child insights into an ancestor hypothesis node."""

    permission: ClassVar[Literal["readonly"]] = "readonly"
    execution_mode: ClassVar[Literal["in_process", "subprocess"]] = "subprocess"
    writes_insights: ClassVar[bool] = False
    required_capabilities: ClassVar[tuple[str, ...]] = ("llm",)
    implementation_dependencies = (prompt_templates,)
    retry_safe = False
    train_only_context = True

    @staticmethod
    def run(request: Any, ctx: OperatorContext) -> DiagnosisReport:
        req = request if isinstance(request, dict) else {}
        parent = req.get("parent")
        parent_snapshot_id = str(getattr(parent, "snapshot_id", "") or req.get("parent_snapshot_id") or "")
        ancestor_id = str(req.get("ancestor_id") or "ROOT")
        ancestor_hyp = str(req.get("ancestor_hypothesis") or "")
        ancestor_context = (
            "This is the ROOT node — produce a global research insight summary."
            if ancestor_id == "ROOT"
            else f"This is node {ancestor_id} (hypothesis: {ancestor_hyp})."
        )
        user_prompt = prompt_templates.PROPAGATE_USER_TEMPLATE.format(
            ancestor_context=ancestor_context,
            children_insights=str(req.get("children_insights") or ""),
        )
        synthesized = invoke_text(
            ctx,
            "arbor-propagate",
            prompt_templates.PROPAGATE_SYSTEM_PROMPT,
            user_prompt,
        ).strip()
        if ctx.record is not None:
            ctx.record("arbor-propagate", {"ancestor_id": ancestor_id, "insight": synthesized})
        return DiagnosisReport(
            parent_snapshot_id=parent_snapshot_id,
            summary=f"Arbor propagate insight to {ancestor_id}",
            findings=(),
            plan=synthesized,
        )
