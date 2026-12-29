# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DarwinX Analyzer DiagnoseOperator (ADDITIVE / PRUNE / CONSOLIDATE)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from corsi.algorithm.darwinx import prompt_templates
from corsi.algorithm.darwinx.operators.diagnose._llm import (
    format_visible_files,
    invoke_non_empty_text,
)
from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnoseInput, DiagnosisReport, DiagnosticFinding
from corsi.substrate.configuration import fields, integer


class DarwinXAnalyzer(DiagnoseOperator):
    """Managed DarwinX DiagnoseOperator covering ADDITIVE, PRUNE, and CONSOLIDATE analysis."""

    implementation_dependencies = (prompt_templates,)
    retry_safe = False
    required_capabilities = ("model",)
    train_only_context = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        del base_dir
        result = fields(config, dict(max_evidence_chars=24000, max_attempts=3))
        integer(result["max_evidence_chars"], "max_evidence_chars", 500)
        integer(result["max_attempts"], "max_attempts", 1)
        return result

    def __init__(self, max_evidence_chars: int = 24000, max_attempts: int = 3) -> None:
        self.max_evidence_chars = max_evidence_chars
        self.max_attempts = max_attempts

    def diagnose(self, parent, rollout, ctx) -> DiagnosisReport:
        return self.run(DiagnoseInput(parent=parent, rollout=rollout), ctx)

    def run(self, request: DiagnoseInput, ctx) -> DiagnosisReport:
        if not isinstance(request, DiagnoseInput):
            raise TypeError(f"DarwinXAnalyzer requires DiagnoseInput, got {type(request).__name__}")
        parent = request.parent
        notes: Mapping[str, Any] = request.stage_notes if isinstance(request.stage_notes, Mapping) else {}
        cfg: Mapping[str, Any] = getattr(ctx, "config", None) or {}

        def _get(key: str, default: Any = None) -> Any:
            if key in notes and notes[key] is not None:
                return notes[key]
            if key in cfg and cfg[key] is not None:
                return cfg[key]
            return default

        max_attempts = int(_get("proposer_max_attempts", self.max_attempts))
        variant_kind = str(_get("variant_kind", "ADDITIVE")).upper()
        budget = int(_get("max_evidence_chars", self.max_evidence_chars))
        file_budget = max(1200, budget // 3)
        evidence_budget = max(1200, budget - file_budget)
        visible_files = format_visible_files(parent, file_budget)
        train_evidence = str(_get("train_evidence", "(no Train failure evidence)"))
        if len(train_evidence) > evidence_budget:
            train_evidence = train_evidence[:evidence_budget] + "\n...[truncated]"
        lineage_diff_block = str(_get("lineage_diff_block", ""))
        if len(lineage_diff_block) > file_budget:
            lineage_diff_block = lineage_diff_block[:file_budget] + "\n...[truncated]"

        step_idx = int(_get("step_idx", 1))
        inner_iter = int(_get("inner_iter", 1))
        max_loop_iters = int(_get("max_loop_iters", 1))
        parent_node_id = str(_get("parent_node_id", "root"))
        parent_score = _get("parent_score", 0.0)
        parent_depth = int(_get("parent_depth", 0))
        claimed_tasks = tuple(str(t) for t in (_get("claimed_tasks", ()) or ()))
        guard_tasks = tuple(str(t) for t in (_get("guard_tasks", ()) or ()))
        solved_tasks = tuple(str(t) for t in (_get("solved_tasks", ()) or ()))

        if variant_kind == "PRUNE":
            sys_prompt = prompt_templates.PRUNE_ANALYZE_SYSTEM_PROMPT
            user_prompt = prompt_templates.PRUNE_ANALYZE_USER_TEMPLATE.format(
                objective=str(_get("objective", "Simplify harness while preserving solved tasks.")),
                step_idx=step_idx,
                inner_iter=inner_iter,
                max_loop_iters=max_loop_iters,
                parent_node_id=parent_node_id,
                parent_score=parent_score,
                parent_depth=parent_depth,
                complexity_summary=str(_get("complexity_summary", "(unmeasured)")),
                lineage_summary=str(_get("lineage_summary", "(root)")),
                solved_tasks=", ".join(solved_tasks) or "(none)",
                collective_knowledge_block=str(_get("collective_knowledge_block", "")),
                lineage_diff_block=lineage_diff_block,
                prior_feedback_block=str(_get("prior_feedback_block", "")),
                visible_files=visible_files,
                train_evidence=train_evidence,
            )
        elif variant_kind == "CONSOLIDATE":
            sys_prompt = prompt_templates.CONSOLIDATE_ANALYZE_SYSTEM_PROMPT
            user_prompt = prompt_templates.CONSOLIDATE_ANALYZE_USER_TEMPLATE.format(
                objective=str(_get("objective", "Consolidate overlapping rules while preserving capability.")),
                step_idx=step_idx,
                inner_iter=inner_iter,
                max_loop_iters=max_loop_iters,
                parent_node_id=parent_node_id,
                parent_score=parent_score,
                parent_depth=parent_depth,
                complexity_summary=str(_get("complexity_summary", "(unmeasured)")),
                lineage_summary=str(_get("lineage_summary", "(root)")),
                solved_tasks=", ".join(solved_tasks) or "(none)",
                collective_knowledge_block=str(_get("collective_knowledge_block", "")),
                lineage_diff_block=lineage_diff_block,
                prior_feedback_block=str(_get("prior_feedback_block", "")),
                visible_files=visible_files,
                train_evidence=train_evidence,
            )
        else:
            sys_prompt = prompt_templates.ANALYZE_SYSTEM_PROMPT
            user_prompt = prompt_templates.ANALYZE_USER_TEMPLATE.format(
                objective=str(_get("objective", "Improve reusable harness capability on Train evidence.")),
                step_idx=step_idx,
                inner_iter=inner_iter,
                max_loop_iters=max_loop_iters,
                parent_node_id=parent_node_id,
                parent_score=parent_score,
                parent_cum_gain=_get("parent_cum_gain", 0.0),
                parent_depth=parent_depth,
                claimed_tasks=", ".join(claimed_tasks) or "(none)",
                guard_tasks=", ".join(guard_tasks) or "(none)",
                target_cluster=str(_get("target_cluster", "general")),
                preserve_extend_block=str(_get("preserve_extend_block", "")),
                routed_code_block=str(_get("routed_code_block", "")),
                collective_knowledge_block=str(_get("collective_knowledge_block", "")),
                self_contrast_block=str(_get("self_contrast_block", "")),
                prior_feedback_block=str(_get("prior_feedback_block", "")),
                visible_files=visible_files,
                train_evidence=train_evidence,
            )

        plan_text = invoke_non_empty_text(
            ctx,
            f"darwinx-analyze-{variant_kind.lower()}",
            sys_prompt,
            user_prompt,
            max_attempts,
        )
        ctx.record("darwinx-analyze-plan", {"variant_kind": variant_kind, "plan": plan_text})

        finding = DiagnosticFinding(
            observation=f"DarwinX {variant_kind} analysis on {len(claimed_tasks)} claimed task(s)",
            hypothesis=plan_text[:500],
            task_ids=claimed_tasks,
            paths=tuple(sorted(parent.files)[:8]),
            components=(),
            insufficient_evidence="",
        )
        header = f"DarwinX {variant_kind} plan (step {step_idx}, iter {inner_iter})"
        summary_parts = [header, plan_text]
        preserve_block = str(_get("preserve_extend_block", "")).strip()
        if preserve_block:
            summary_parts.append(preserve_block)
        routed_block = str(_get("routed_code_block", "")).strip()
        if routed_block:
            summary_parts.append(routed_block)
        summary = "\n\n".join(summary_parts)
        return DiagnosisReport(
            parent_snapshot_id=parent.snapshot_id,
            summary=summary,
            findings=(finding,),
            plan=plan_text,
        )
