# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Optional Coding-Agent Executor for Arbor layered on AgenticMutator."""

from __future__ import annotations

from collections.abc import Mapping
from contextvars import ContextVar

from corsi.algorithm.ahe.operators.optimize.ahe_agentic_mutator import runtime_path
from corsi.algorithm.arbor.prompt_templates import EXECUTOR_GUIDANCE_TEMPLATE
from corsi.contracts.models import DiagnosisReport, EditTask
from corsi.orchestration.operator.optimize.agentic_mutator import AgenticMutator

_CURRENT_GUIDANCE: ContextVar[str | None] = ContextVar("arbor_executor_guidance", default=None)


def _format_guidance_from_notes(notes: Mapping[str, object]) -> str:
    ancestor_insights = str(notes.get("ancestor_insights") or "").strip()
    additional_context = str(notes.get("additional_context") or "").strip()
    resume_context = str(notes.get("resume_context") or "").strip()
    return EXECUTOR_GUIDANCE_TEMPLATE.format(
        node_id=str(notes.get("node_id") or "leaf"),
        depth=int(notes.get("node_depth") or 2),
        attempt=int(notes.get("node_attempt") or 1),
        hypothesis=str(notes.get("hypothesis") or ""),
        primary_metric=str(notes.get("primary_metric") or "score"),
        metric_direction=str(notes.get("metric_direction") or "maximize"),
        baseline_score=notes.get("baseline_score"),
        trunk_score=notes.get("trunk_score"),
        ancestor_insights=(ancestor_insights + "\n\n") if ancestor_insights else "",
        additional_context_block=(
            f"## Coordinator Implementation Hints\n\n{additional_context}\n\n"
            if additional_context
            else ""
        ),
        resume_context_block=(resume_context + "\n\n") if resume_context else "",
    ).strip()


class ArborAgenticExecutor(AgenticMutator):
    """Hypothesis-bound Coding Agent Executor operating inside CO-RSI's isolated workspace."""

    session_scope = None

    def edit(self, workspace, request, ctx):
        guidance: str | None = None
        if isinstance(request, EditTask):
            notes = request.stage_notes if isinstance(request.stage_notes, Mapping) else {}
            if notes.get("node_id") or notes.get("hypothesis"):
                guidance = _format_guidance_from_notes(notes)
            elif notes.get("arbor_guidance"):
                guidance = str(notes["arbor_guidance"]).strip()
        elif isinstance(request, DiagnosisReport) and request.plan:
            guidance = request.plan.strip()
        token = _CURRENT_GUIDANCE.set(guidance)
        try:
            return super().edit(workspace, request, ctx)
        finally:
            _CURRENT_GUIDANCE.reset(token)

    @staticmethod
    def prepare_session(workspace, state, prompt_file, ctx) -> None:
        del workspace, state, ctx
        guidance = _CURRENT_GUIDANCE.get()
        if not guidance:
            return
        current = prompt_file.read_text(encoding="utf-8")
        prompt_file.chmod(0o644)
        prompt_file.write_text(current + "\n\n" + guidance + "\n", encoding="utf-8")
        prompt_file.chmod(0o444)

    @staticmethod
    def prepare_delivery(candidate, before, after, state, log, ctx):
        return {p: b for p, b in after.items() if p in before or not runtime_path(p)}
