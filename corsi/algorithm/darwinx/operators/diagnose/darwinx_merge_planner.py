# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Standalone DarwinX merge planner ReadOperator emitting standard EditTask."""

from __future__ import annotations

from typing import ClassVar, Literal

from corsi.algorithm.darwinx import prompt_templates
from corsi.algorithm.darwinx.operators.diagnose._llm import (
    format_visible_files,
    invoke_non_empty_text,
)
from corsi.contracts.models import EditTask, OperatorContext, UnifiedDiff


class DarwinXMergePlanner:
    """Plan how to merge complementary changes from a secondary parent onto primary."""

    permission: ClassVar[Literal["readonly"]] = "readonly"
    execution_mode: ClassVar[Literal["in_process", "subprocess"]] = "subprocess"
    writes_insights: ClassVar[bool] = False
    required_capabilities: ClassVar[tuple[str, ...]] = ("llm",)
    implementation_dependencies = (prompt_templates,)
    train_only_context = True

    def __init__(self, max_evidence_chars: int = 24000, max_attempts: int = 3) -> None:
        self.max_evidence_chars = max(500, int(max_evidence_chars))
        self.max_attempts = max(1, int(max_attempts))

    def _run_llm_merge_plan(self, req: dict, ctx: OperatorContext) -> EditTask:
        parent = req.get("parent")
        budget = int(
            req["max_evidence_chars"]
            if req.get("max_evidence_chars") is not None
            else self.max_evidence_chars
        )
        max_attempts = int(
            req["proposer_max_attempts"]
            if req.get("proposer_max_attempts") is not None
            else self.max_attempts
        )
        file_budget = max(1200, budget // 2)
        diff_budget = max(1200, budget - file_budget)
        primary_files = format_visible_files(parent, file_budget) if parent is not None else "(no UTF-8 visible files)"
        secondary_diffs = str(req.get("secondary_diffs") or "(no diffs)")
        if len(secondary_diffs) > diff_budget:
            secondary_diffs = secondary_diffs[:diff_budget] + "\n...[truncated]"

        user_prompt = prompt_templates.MERGE_PLAN_USER_TEMPLATE.format(
            objective=str(req.get("objective") or "Combine complementary parent harnesses preserving union wins."),
            step_idx=int(req.get("step_idx") or 1),
            primary_id=str(req.get("primary_id") or ""),
            primary_score=req.get("primary_score", 0.0),
            primary_unique=", ".join(req.get("primary_unique") or ()) or "(none)",
            secondary_summary=str(req.get("secondary_summary") or ""),
            merge_contract_block=str(req.get("merge_contract_block") or ""),
            collective_knowledge_block=str(req.get("collective_knowledge_block") or ""),
            primary_files=primary_files,
            secondary_diffs=secondary_diffs,
        )
        plan_text = invoke_non_empty_text(
            ctx,
            "darwinx-merge-plan",
            prompt_templates.MERGE_PLAN_SYSTEM_PROMPT,
            user_prompt,
            max_attempts,
        )
        if ctx.record is not None:
            ctx.record("darwinx-merge-plan", {"plan": plan_text})
        focus_paths = tuple(sorted(parent.files)[:8]) if parent is not None else ()
        return EditTask(focus_paths=focus_paths, instruction=plan_text)

    def run(self, request: object, ctx: OperatorContext) -> EditTask:
        """Build a merge EditTask preserving union wins across changed paths."""
        req = request if isinstance(request, dict) else {}
        has_merge_ctx = "primary_id" in req and "merge_contract_block" in req
        if req.get("mode") == "merge_plan" or (has_merge_ctx and ctx.llm is not None):
            return self._run_llm_merge_plan(req, ctx)
        diff_obj = req.get("diff")
        primary_view = req.get("parent_view")
        parent_ids = req.get("parent_ids")
        has_pair = isinstance(parent_ids, (tuple, list)) and len(parent_ids) >= 2
        if diff_obj is None and ctx.state is not None and has_pair:
            primary_id = str(parent_ids[0])
            secondary_id = str(parent_ids[1])
            primary_view = ctx.state.view(primary_id)
            diff_obj = ctx.state.diff(secondary_id, against=primary_id)
        changed_paths: tuple[str, ...] = ()
        patch = ""
        if isinstance(diff_obj, UnifiedDiff):
            changed_paths = tuple(change.path for change in diff_obj.files)
            patch = diff_obj.patch
        if not changed_paths and primary_view is not None:
            changed_paths = tuple(sorted(primary_view.files))[:4]
        insights = ctx.state.insights(focus_paths=changed_paths, limit=4) if ctx.state is not None else ()
        insight_lines = [f"- {item.summary}" for item in insights]
        use_llm = bool(req.get("use_llm", True))
        if use_llm and ctx.llm is not None and hasattr(ctx.llm, "ask"):
            prompt_parts = [
                f"Merge complementary changes onto paths: {', '.join(changed_paths) or '(none)'}.",
                "Preserve strengths of both parents without introducing regressions.",
            ]
            if patch:
                prompt_parts.append(f"Secondary diff:\n{patch[:3000]}")
            if insight_lines:
                prompt_parts.append("Relevant insights:\n" + "\n".join(insight_lines))
            instruction = str(ctx.llm.ask("\n\n".join(prompt_parts))).strip()
            return EditTask(focus_paths=changed_paths, instruction=instruction)
        base_note = (
            f"Merge complementary changes across {', '.join(changed_paths)} "
            "preserving union wins from both parents."
            if changed_paths
            else "Merge complementary parent improvements preserving union wins."
        )
        if patch:
            base_note = f"{base_note}\nDiff summary:\n{patch[:1200]}"
        if insight_lines:
            base_note = f"{base_note}\nInsights:\n" + "\n".join(insight_lines)
        return EditTask(focus_paths=changed_paths, instruction=base_note)
