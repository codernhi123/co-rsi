# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DarwinX Proposer / Reasoned Verifier / Parent Selector DiagnoseOperator."""

from __future__ import annotations

import json
import re
from typing import Any

from corsi.algorithm.darwinx import prompt_templates
from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnosisReport, DiagnosticFinding
from corsi.orchestration.worker_capability import invoke_worker
from corsi.substrate.configuration import fields, integer

_VERDICT_NORMALIZE = {
    "PROMOTE": "PROMOTE",
    "ACCEPT": "PROMOTE",
    "KEEP": "PROMOTE",
    "ARCHIVE": "ARCHIVE",
    "STEPPING_STONE": "ARCHIVE",
    "REJECT": "REJECT",
    "REVERT": "REJECT",
    "POISON": "POISON",
    "CHEAT": "POISON",
    "TAMPER": "POISON",
}


def _format_visible_files(parent, max_chars: int) -> str:
    sections: list[str] = []
    used = 0
    for path, raw in sorted(parent.files.items()):
        raw_bytes = raw.content if hasattr(raw, "content") else raw
        try:
            text = raw_bytes.decode("utf-8")
        except (UnicodeDecodeError, AttributeError):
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
    text = str(reply or "").strip()
    if not text:
        return None
    fenced = re.findall(r"```(?:json)?\s*(.*?)```", text, flags=re.S)
    candidates = [*reversed(fenced), text]
    for candidate in candidates:
        chunk = candidate.strip()
        try:
            parsed = json.loads(chunk)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            start = chunk.find("{")
            end = chunk.rfind("}")
            if start != -1 and end > start:
                stop = end + 1
                try:
                    parsed = json.loads(chunk[start:stop])
                    if isinstance(parsed, dict):
                        return parsed
                except json.JSONDecodeError:
                    continue
    return None


def _invoke_text(ctx, name: str, system_prompt: str, user_message: str) -> str:
    if ctx.record is None or (ctx.model is None and ctx.ask is None):
        raise ValueError("Managed model and artifact capabilities are required")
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


def _invoke_json_with_retry(
    ctx,
    name: str,
    system_prompt: str,
    user_message: str,
    max_attempts: int,
    *,
    validator=None,
) -> tuple[dict[str, Any] | None, str]:
    last_reply = ""
    for attempt_idx in range(max(1, max_attempts)):
        call_name = name if attempt_idx == 0 else f"{name}-retry-{attempt_idx}"
        prompt = (
            user_message
            if attempt_idx == 0
            else (
                user_message
                + "\n\n[FORMAT REMINDER] Previous response was invalid JSON or missed required fields/enums. "
                "Return ONLY one valid JSON object matching the required schema."
            )
        )
        last_reply = _invoke_text(ctx, call_name, system_prompt, prompt)
        parsed = _parse_json_object(last_reply)
        if parsed is not None and (validator is None or validator(parsed)):
            return parsed, last_reply
    return None, last_reply


def _invoke_non_empty_text(
    ctx,
    name: str,
    system_prompt: str,
    user_message: str,
    max_attempts: int,
) -> str:
    for attempt_idx in range(max(1, max_attempts)):
        call_name = name if attempt_idx == 0 else f"{name}-retry-{attempt_idx}"
        prompt = (
            user_message
            if attempt_idx == 0
            else (
                user_message
                + "\n\n[RETRY] Previous response was empty. Provide a concrete, non-empty harness edit plan."
            )
        )
        text = _invoke_text(ctx, call_name, system_prompt, prompt).strip()
        if text:
            return text
    raise ValueError(f"{name} returned empty plan after {max(1, max_attempts)} attempt(s)")


class DarwinXProposer(DiagnoseOperator):
    """Managed DarwinX Diagnose operator covering analyze, merge_plan, verdict, and parent_select."""

    implementation_dependencies = (prompt_templates,)
    retry_safe = False
    required_capabilities = ("model",)
    train_only_context = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(config, dict(max_evidence_chars=24000, max_attempts=3))
        integer(result["max_evidence_chars"], "max_evidence_chars", 500)
        integer(result["max_attempts"], "max_attempts", 1)
        return result

    def __init__(self, max_evidence_chars: int = 24000, max_attempts: int = 3) -> None:
        self.max_evidence_chars = max_evidence_chars
        self.max_attempts = max_attempts

    def diagnose(self, parent, rollout, ctx) -> DiagnosisReport:
        meta = dict(ctx.inputs) if getattr(ctx, "inputs", None) else {}
        mode = str(meta.get("darwinx_mode") or "analyze").strip().lower()
        max_attempts = int(meta.get("proposer_max_attempts", self.max_attempts))

        if mode == "verdict":
            return self._run_verdict(parent, meta, ctx, max_attempts)
        if mode == "parent_select":
            return self._run_parent_select(parent, meta, ctx, max_attempts)
        if mode == "merge_plan":
            return self._run_merge_plan(parent, meta, ctx, max_attempts)
        return self._run_analyze(parent, meta, ctx, max_attempts)

    def _run_analyze(self, parent, meta: dict[str, Any], ctx, max_attempts: int) -> DiagnosisReport:
        variant_kind = str(meta.get("variant_kind") or "ADDITIVE").upper()
        budget = int(meta.get("max_evidence_chars", self.max_evidence_chars))
        file_budget = max(1200, budget // 3)
        evidence_budget = max(1200, budget - file_budget)
        visible_files = _format_visible_files(parent, file_budget)
        train_evidence = str(meta.get("train_evidence") or "(no Train failure evidence)")
        if len(train_evidence) > evidence_budget:
            train_evidence = train_evidence[:evidence_budget] + "\n...[truncated]"
        lineage_diff_block = str(meta.get("lineage_diff_block") or "")
        if len(lineage_diff_block) > file_budget:
            lineage_diff_block = lineage_diff_block[:file_budget] + "\n...[truncated]"

        if variant_kind == "PRUNE":
            sys_prompt = prompt_templates.PRUNE_ANALYZE_SYSTEM_PROMPT
            user_prompt = prompt_templates.PRUNE_ANALYZE_USER_TEMPLATE.format(
                objective=str(meta.get("objective") or "Simplify harness while preserving solved tasks."),
                step_idx=int(meta.get("step_idx", 1)),
                inner_iter=int(meta.get("inner_iter", 1)),
                max_loop_iters=int(meta.get("max_loop_iters", 1)),
                parent_node_id=str(meta.get("parent_node_id") or "root"),
                parent_score=meta.get("parent_score", 0.0),
                parent_depth=int(meta.get("parent_depth", 0)),
                complexity_summary=str(meta.get("complexity_summary") or "(unmeasured)"),
                lineage_summary=str(meta.get("lineage_summary") or "(root)"),
                solved_tasks=", ".join(meta.get("solved_tasks") or ()) or "(none)",
                collective_knowledge_block=str(meta.get("collective_knowledge_block") or ""),
                lineage_diff_block=lineage_diff_block,
                prior_feedback_block=str(meta.get("prior_feedback_block") or ""),
                visible_files=visible_files,
                train_evidence=train_evidence,
            )
        elif variant_kind == "CONSOLIDATE":
            sys_prompt = prompt_templates.CONSOLIDATE_ANALYZE_SYSTEM_PROMPT
            user_prompt = prompt_templates.CONSOLIDATE_ANALYZE_USER_TEMPLATE.format(
                objective=str(meta.get("objective") or "Consolidate overlapping rules while preserving capability."),
                step_idx=int(meta.get("step_idx", 1)),
                inner_iter=int(meta.get("inner_iter", 1)),
                max_loop_iters=int(meta.get("max_loop_iters", 1)),
                parent_node_id=str(meta.get("parent_node_id") or "root"),
                parent_score=meta.get("parent_score", 0.0),
                parent_depth=int(meta.get("parent_depth", 0)),
                complexity_summary=str(meta.get("complexity_summary") or "(unmeasured)"),
                lineage_summary=str(meta.get("lineage_summary") or "(root)"),
                solved_tasks=", ".join(meta.get("solved_tasks") or ()) or "(none)",
                collective_knowledge_block=str(meta.get("collective_knowledge_block") or ""),
                lineage_diff_block=lineage_diff_block,
                prior_feedback_block=str(meta.get("prior_feedback_block") or ""),
                visible_files=visible_files,
                train_evidence=train_evidence,
            )
        else:
            sys_prompt = prompt_templates.ANALYZE_SYSTEM_PROMPT
            user_prompt = prompt_templates.ANALYZE_USER_TEMPLATE.format(
                objective=str(meta.get("objective") or "Improve reusable harness capability on Train evidence."),
                step_idx=int(meta.get("step_idx", 1)),
                inner_iter=int(meta.get("inner_iter", 1)),
                max_loop_iters=int(meta.get("max_loop_iters", 1)),
                parent_node_id=str(meta.get("parent_node_id") or "root"),
                parent_score=meta.get("parent_score", 0.0),
                parent_cum_gain=meta.get("parent_cum_gain", 0.0),
                parent_depth=int(meta.get("parent_depth", 0)),
                claimed_tasks=", ".join(meta.get("claimed_tasks") or ()) or "(none)",
                guard_tasks=", ".join(meta.get("guard_tasks") or ()) or "(none)",
                target_cluster=str(meta.get("target_cluster") or "general"),
                preserve_extend_block=str(meta.get("preserve_extend_block") or ""),
                routed_code_block=str(meta.get("routed_code_block") or ""),
                collective_knowledge_block=str(meta.get("collective_knowledge_block") or ""),
                self_contrast_block=str(meta.get("self_contrast_block") or ""),
                prior_feedback_block=str(meta.get("prior_feedback_block") or ""),
                visible_files=visible_files,
                train_evidence=train_evidence,
            )

        plan_text = _invoke_non_empty_text(
            ctx,
            f"darwinx-analyze-{variant_kind.lower()}",
            sys_prompt,
            user_prompt,
            max_attempts,
        )
        ctx.record("darwinx-analyze-plan", {"variant_kind": variant_kind, "plan": plan_text})

        claimed = tuple(str(t) for t in (meta.get("claimed_tasks") or ()))
        finding = DiagnosticFinding(
            observation=f"DarwinX {variant_kind} analysis on {len(claimed)} claimed task(s)",
            hypothesis=plan_text[:500],
            task_ids=claimed,
            paths=tuple(sorted(parent.files)[:8]),
            components=(),
            insufficient_evidence="",
        )
        header = f"DarwinX {variant_kind} plan (step {meta.get('step_idx', 1)}, iter {meta.get('inner_iter', 1)})"
        summary_parts = [header, plan_text]
        preserve_block = str(meta.get("preserve_extend_block") or "").strip()
        if preserve_block:
            summary_parts.append(preserve_block)
        routed_block = str(meta.get("routed_code_block") or "").strip()
        if routed_block:
            summary_parts.append(routed_block)
        summary = "\n\n".join(summary_parts)
        return DiagnosisReport(
            parent_snapshot_id=parent.snapshot_id,
            summary=summary,
            findings=(finding,),
            plan=plan_text,
        )

    def _run_merge_plan(self, parent, meta: dict[str, Any], ctx, max_attempts: int) -> DiagnosisReport:
        budget = int(meta.get("max_evidence_chars", self.max_evidence_chars))
        file_budget = max(1200, budget // 2)
        diff_budget = max(1200, budget - file_budget)
        primary_files = _format_visible_files(parent, file_budget)
        secondary_diffs = str(meta.get("secondary_diffs") or "(no diffs)")
        if len(secondary_diffs) > diff_budget:
            secondary_diffs = secondary_diffs[:diff_budget] + "\n...[truncated]"

        user_prompt = prompt_templates.MERGE_PLAN_USER_TEMPLATE.format(
            objective=str(meta.get("objective") or "Combine complementary parent harnesses preserving union wins."),
            step_idx=int(meta.get("step_idx", 1)),
            primary_id=str(meta.get("primary_id") or ""),
            primary_score=meta.get("primary_score", 0.0),
            primary_unique=", ".join(meta.get("primary_unique") or ()) or "(none)",
            secondary_summary=str(meta.get("secondary_summary") or ""),
            merge_contract_block=str(meta.get("merge_contract_block") or ""),
            collective_knowledge_block=str(meta.get("collective_knowledge_block") or ""),
            primary_files=primary_files,
            secondary_diffs=secondary_diffs,
        )
        plan_text = _invoke_non_empty_text(
            ctx,
            "darwinx-merge-plan",
            prompt_templates.MERGE_PLAN_SYSTEM_PROMPT,
            user_prompt,
            max_attempts,
        )
        ctx.record("darwinx-merge-plan", {"plan": plan_text})
        finding = DiagnosticFinding(
            observation=f"DarwinX recombination plan anchored at {meta.get('primary_id', '')}",
            hypothesis=plan_text[:500],
            task_ids=tuple(str(t) for t in (meta.get("union_tasks") or ())[:12]),
            paths=tuple(sorted(parent.files)[:8]),
            components=(),
            insufficient_evidence="",
        )
        merge_header = f"DarwinX merge plan (step {meta.get('step_idx', 1)})"
        summary_parts = [merge_header, plan_text]
        merge_contract = str(meta.get("merge_contract_block") or "").strip()
        if merge_contract:
            summary_parts.append(merge_contract)
        return DiagnosisReport(
            parent_snapshot_id=parent.snapshot_id,
            summary="\n\n".join(summary_parts),
            findings=(finding,),
            plan=plan_text,
        )

    @staticmethod
    def _run_verdict(parent, meta: dict[str, Any], ctx, max_attempts: int) -> DiagnosisReport:
        user_prompt = prompt_templates.REASONED_VERDICT_USER_TEMPLATE.format(
            variant_kind=str(meta.get("variant_kind") or "ADDITIVE"),
            surface=str(meta.get("surface") or "unknown"),
            k_samples=int(meta.get("k_samples", 1)),
            net_gain=meta.get("net_gain", 0.0),
            bounded_regression=meta.get("bounded_regression", 0.0),
            regression_tolerance=meta.get("regression_tolerance", 0.0),
            complexity_block=str(meta.get("complexity_block") or ""),
            task_deltas_block=str(meta.get("task_deltas_block") or "(none)"),
            diff_summary=str(meta.get("diff_summary") or "(no diff)")[:2000],
            analysis_summary=str(meta.get("analysis_summary") or "(none)")[:1500],
            collective_knowledge_block=str(meta.get("collective_knowledge_block") or "")[:3000],
        )

        def _valid_verdict(obj: dict[str, Any]) -> bool:
            raw_dec = str(obj.get("decision") or "").strip().upper()
            return raw_dec in _VERDICT_NORMALIZE

        parsed, raw_reply = _invoke_json_with_retry(
            ctx,
            "darwinx-verdict",
            prompt_templates.REASONED_VERDICT_SYSTEM_PROMPT,
            user_prompt,
            max_attempts,
            validator=_valid_verdict,
        )
        payload: dict[str, Any] = {"available": False}
        if isinstance(parsed, dict):
            raw_decision = str(parsed.get("decision") or "").strip().upper()
            normalized = _VERDICT_NORMALIZE.get(raw_decision)
            if normalized is not None:
                try:
                    conf = float(parsed.get("confidence", 0.5))
                except (TypeError, ValueError):
                    conf = 0.5
                payload = {
                    "available": True,
                    "decision": normalized,
                    "confidence": max(0.0, min(1.0, conf)),
                    "rationale": str(parsed.get("rationale") or "")[:400],
                    "lesson": str(parsed.get("lesson") or "")[:400],
                    "next_directive": str(parsed.get("next_directive") or "")[:300],
                    "surface": str(meta.get("surface") or ""),
                }
        if not payload["available"]:
            payload["raw_reply"] = raw_reply[:300]
        ctx.record("darwinx-verdict", payload)
        return DiagnosisReport(
            parent_snapshot_id=parent.snapshot_id,
            summary=f"DarwinX verdict: {payload.get('decision', 'FALLBACK')}",
            findings=(),
            plan=json.dumps(payload, ensure_ascii=False),
        )

    @staticmethod
    def _run_parent_select(parent, meta: dict[str, Any], ctx, max_attempts: int) -> DiagnosisReport:
        cards = list(meta.get("archive_cards") or ())
        valid_ids = {str(card.get("node_id") or "").strip() for card in cards if isinstance(card, dict)}
        valid_ids.discard("")
        user_prompt = prompt_templates.LLM_PARENT_SELECT_USER_TEMPLATE.format(
            step_idx=int(meta.get("step_idx", 1)),
            archive_cards_json=json.dumps(cards, ensure_ascii=False, indent=2),
            collective_knowledge_block=str(meta.get("collective_knowledge_block") or "")[:2000],
        )

        def _valid_parent(obj: dict[str, Any]) -> bool:
            picked = str(obj.get("node_id") or "").strip()
            if not picked:
                return False
            return (not valid_ids) or (picked in valid_ids)

        parsed, raw_reply = _invoke_json_with_retry(
            ctx,
            "darwinx-parent-select",
            prompt_templates.LLM_PARENT_SELECT_SYSTEM_PROMPT,
            user_prompt,
            max_attempts,
            validator=_valid_parent,
        )
        selected_id = ""
        rationale = ""
        if isinstance(parsed, dict):
            selected_id = str(parsed.get("node_id") or "").strip()
            rationale = str(parsed.get("rationale") or "").strip()[:200]
        payload = {"node_id": selected_id, "rationale": rationale, "raw_reply": raw_reply[:200]}
        ctx.record("darwinx-parent-select", payload)
        return DiagnosisReport(
            parent_snapshot_id=parent.snapshot_id,
            summary=f"DarwinX parent select: {selected_id or 'fallback'}",
            findings=(),
            plan=json.dumps(payload, ensure_ascii=False),
        )
