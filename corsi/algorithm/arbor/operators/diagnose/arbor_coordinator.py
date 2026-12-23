# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Arbor Coordinator DiagnoseOperator (OBSERVE/IDEATE/SELECT, DISTILL, PROPAGATE, DECIDE)."""

from __future__ import annotations

import json
import re
from typing import Any

from corsi.algorithm.arbor import prompt_templates
from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnosisReport, DiagnosticFinding
from corsi.orchestration.worker_capability import invoke_worker
from corsi.substrate.configuration import fields, integer


def _format_visible_files(parent, max_chars: int) -> str:
    sections: list[str] = []
    used = 0
    for path in sorted(parent.files):
        raw = parent.files[path]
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
                try:
                    stop = end + 1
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
) -> tuple[dict[str, Any] | None, str]:
    last_reply = ""
    for attempt_idx in range(max(1, max_attempts)):
        call_name = name if attempt_idx == 0 else f"{name}-retry-{attempt_idx}"
        prompt = (
            user_message
            if attempt_idx == 0
            else (
                user_message
                + "\n\n[FORMAT REMINDER] Your previous reply could not be parsed as a JSON object. "
                "Return ONLY raw valid JSON matching the required schema."
            )
        )
        last_reply = _invoke_text(ctx, call_name, system_prompt, prompt)
        parsed = _parse_json_object(last_reply)
        if parsed is not None:
            return parsed, last_reply
    return None, last_reply


def _format_hypothesis_entry(item: dict[str, Any]) -> str:
    raw = str(item.get("hypothesis") or "").strip()
    if raw and "Mechanism:" in raw and "Hypothesis:" in raw:
        return raw
    mechanism = str(item.get("mechanism") or "").strip()
    hyp = raw or str(item.get("idea") or "").strip()
    observable = str(item.get("observable") or "").strip()
    conflicts = str(item.get("conflicts") or "").strip()
    if mechanism or observable or conflicts:
        return "\n".join(
            [
                f"Mechanism: {mechanism or hyp}",
                f"Hypothesis: {hyp or mechanism}",
                f"Observable: {observable or 'Measurable gain on Train (B_dev) without regressions'}",
                f"Conflicts: {conflicts or 'none — attacks an unexplored axis'}",
            ]
        )
    return hyp


class ArborCoordinator(DiagnoseOperator):
    """Managed Arbor Coordinator covering Plan (Observe/Ideate/Select), Distill, Propagate, and Decide."""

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
        mode = str(meta.get("arbor_mode") or "plan").strip().lower()
        max_attempts = int(meta.get("coordinator_max_attempts", self.max_attempts))

        if mode == "distill":
            return self._run_distill(parent, meta, ctx, max_attempts)
        if mode == "propagate":
            return self._run_propagate(parent, meta, ctx)
        if mode == "decide":
            return self._run_decide(parent, meta, ctx, max_attempts)
        return self._run_plan(parent, meta, ctx, max_attempts)

    def _run_plan(self, parent, meta: dict[str, Any], ctx, max_attempts: int) -> DiagnosisReport:
        skills_enabled = bool(meta.get("skills_enabled", True))
        ideate_guide = (
            prompt_templates.IDEA_DRAFTING_SKILL
            if skills_enabled
            else prompt_templates.FREEFORM_IDEATE_GUIDE
        )
        max_depth = meta.get("max_tree_depth")
        depth_desc = str(max_depth) if max_depth is not None else "unlimited"
        convergence_text = str(meta.get("convergence_intervention") or "").strip()
        convergence_block = (
            f"## Convergence Intervention\n{convergence_text}\n\n" if convergence_text else ""
        )

        budget = int(meta.get("max_evidence_chars", self.max_evidence_chars))
        file_budget = max(1200, budget // 3)
        evidence_budget = max(1200, budget - file_budget)
        trunk_files = _format_visible_files(parent, file_budget)
        train_evidence = str(meta.get("train_evidence") or "(no Train failure evidence available)")
        if len(train_evidence) > evidence_budget:
            train_evidence = train_evidence[:evidence_budget] + "\n...[truncated]"

        user_prompt = prompt_templates.COORDINATOR_PLAN_USER_TEMPLATE.format(
            objective=str(meta.get("objective") or "Improve reusable task solving on Train evidence."),
            round_idx=int(meta.get("round_idx", 1)),
            completed_cycles=int(meta.get("completed_cycles", 0)),
            max_cycles=int(meta.get("max_cycles", 20)),
            remaining_attempts=int(meta.get("remaining_attempts", 1)),
            max_tree_depth_desc=depth_desc,
            flat_tree_mode=bool(meta.get("flat_tree_mode", False)),
            branching_factor=int(meta.get("branching_factor", 3)),
            slot_budget=int(meta.get("slot_budget", 1)),
            primary_metric=str(meta.get("primary_metric") or "score"),
            metric_direction=str(meta.get("metric_direction") or "maximize"),
            merge_threshold=meta.get("merge_threshold", 0.05),
            merge_threshold_mode=str(meta.get("merge_threshold_mode") or "absolute"),
            ideate_guide=ideate_guide,
            tree_compact=str(meta.get("tree_compact") or ""),
            tree_constraints=str(meta.get("tree_constraints") or ""),
            convergence_block=convergence_block,
            trunk_files=trunk_files,
            train_evidence=train_evidence,
        )

        parsed, raw_reply = _invoke_json_with_retry(
            ctx,
            "arbor-plan",
            prompt_templates.COORDINATOR_PLAN_SYSTEM_PROMPT,
            user_prompt,
            max_attempts,
        )
        if parsed is None:
            fallback_hyp = raw_reply[:400].strip() or "Address observed Train failure patterns directly."
            parsed = {
                "probe_block": {},
                "prune_nodes": [],
                "add_nodes": [
                    {
                        "temp_id": "fallback_1",
                        "parent_id": "ROOT",
                        "hypothesis": (
                            "Mechanism: Targeted bottleneck refinement on visible editable files\n"
                            f"Hypothesis: {fallback_hyp}\n"
                            "Observable: Higher Train (B_dev) primary metric without regressions\n"
                            "Conflicts: none — fallback after unstructured Coordinator reply"
                        ),
                        "additional_context": "Address the highest-impact Train failure class cleanly.",
                    }
                ],
                "select_nodes": [{"node_id": "fallback_1", "additional_context": ""}],
                "should_stop": False,
                "stop_reason": "",
            }

        normalized_adds: list[dict[str, Any]] = []
        for raw_item in parsed.get("add_nodes") or ():
            if not isinstance(raw_item, dict):
                continue
            hyp = _format_hypothesis_entry(raw_item)
            if not hyp:
                continue
            normalized_adds.append(
                {
                    "temp_id": str(raw_item.get("temp_id") or "").strip(),
                    "parent_id": str(raw_item.get("parent_id") or "ROOT").strip() or "ROOT",
                    "hypothesis": hyp,
                    "additional_context": str(raw_item.get("additional_context") or "").strip(),
                }
            )

        normalized_selects: list[dict[str, Any]] = []
        for raw_sel in parsed.get("select_nodes") or ():
            if isinstance(raw_sel, str) and raw_sel.strip():
                normalized_selects.append({"node_id": raw_sel.strip(), "additional_context": ""})
            elif isinstance(raw_sel, dict):
                nid = str(raw_sel.get("node_id") or "").strip()
                if nid:
                    normalized_selects.append(
                        {
                            "node_id": nid,
                            "additional_context": str(raw_sel.get("additional_context") or "").strip(),
                        }
                    )

        normalized_prunes: list[dict[str, str]] = []
        for raw_prune in parsed.get("prune_nodes") or ():
            if isinstance(raw_prune, dict):
                nid = str(raw_prune.get("node_id") or "").strip()
                if nid:
                    normalized_prunes.append(
                        {
                            "node_id": nid,
                            "reason": str(raw_prune.get("reason") or "Pruned by Coordinator").strip(),
                        }
                    )

        payload = {
            "probe_block": parsed.get("probe_block") if isinstance(parsed.get("probe_block"), dict) else {},
            "prune_nodes": normalized_prunes,
            "add_nodes": normalized_adds,
            "select_nodes": normalized_selects,
            "should_stop": bool(parsed.get("should_stop", False)),
            "stop_reason": str(parsed.get("stop_reason") or "").strip(),
        }
        ctx.record("arbor-plan", payload)

        findings = tuple(
            DiagnosticFinding(
                observation=str(payload["probe_block"].get("first_principles") or item["hypothesis"])[:240],
                hypothesis=item["hypothesis"],
                task_ids=(),
                paths=tuple(sorted(parent.files)[:8]),
                components=(),
                insufficient_evidence="",
            )
            for item in normalized_adds[:6]
        )
        summary = (
            f"Arbor round {meta.get('round_idx', 1)} plan: "
            f"+{len(normalized_adds)} hypotheses, "
            f"select {len(normalized_selects)}, "
            f"prune {len(normalized_prunes)}"
        )
        return DiagnosisReport(
            parent_snapshot_id=parent.snapshot_id,
            summary=summary,
            findings=findings,
            plan=json.dumps(payload, ensure_ascii=False),
        )

    @staticmethod
    def _run_distill(parent, meta: dict[str, Any], ctx, max_attempts: int) -> DiagnosisReport:
        user_prompt = prompt_templates.DISTILL_USER_TEMPLATE.format(
            node_id=str(meta.get("node_id") or ""),
            hypothesis=str(meta.get("hypothesis") or ""),
            ancestor_insights=str(meta.get("ancestor_insights") or "(none)"),
            diff_summary=str(meta.get("diff_summary") or "(no diff recorded)"),
            primary_metric=str(meta.get("primary_metric") or "score"),
            metric_direction=str(meta.get("metric_direction") or "maximize"),
            trunk_score=meta.get("trunk_score"),
            candidate_score=meta.get("candidate_score"),
            signed_gain=meta.get("signed_gain"),
            graded_count=int(meta.get("graded_count", 0)),
            total_count=int(meta.get("total_count", 0)),
            trace_excerpt=str(meta.get("trace_excerpt") or "(no traces)"),
        )
        parsed, raw_reply = _invoke_json_with_retry(
            ctx,
            "arbor-distill",
            prompt_templates.DISTILL_SYSTEM_PROMPT,
            user_prompt,
            max_attempts,
        )
        if parsed is None:
            fallback_result = (
                f"Train score={meta.get('candidate_score')} vs trunk={meta.get('trunk_score')} "
                f"(gain={meta.get('signed_gain')})."
            )
            fallback_insight = (raw_reply or fallback_result).strip()[:500]
            payload = {"result": fallback_result, "insight": fallback_insight}
        else:
            payload = {
                "result": str(parsed.get("result") or "").strip()
                or f"Train score={meta.get('candidate_score')} (gain={meta.get('signed_gain')}).",
                "insight": str(parsed.get("insight") or "").strip()
                or str(parsed.get("result") or "").strip()
                or "Experiment completed; inspect score delta for direction quality.",
            }
        ctx.record("arbor-distill", payload)
        return DiagnosisReport(
            parent_snapshot_id=parent.snapshot_id,
            summary=f"Arbor distill node {meta.get('node_id')}",
            findings=(),
            plan=json.dumps(payload, ensure_ascii=False),
        )

    @staticmethod
    def _run_propagate(parent, meta: dict[str, Any], ctx) -> DiagnosisReport:
        ancestor_id = str(meta.get("ancestor_id") or "ROOT")
        ancestor_hyp = str(meta.get("ancestor_hypothesis") or "")
        ancestor_context = (
            "This is the ROOT node — produce a global research insight summary."
            if ancestor_id == "ROOT"
            else f"This is node {ancestor_id} (hypothesis: {ancestor_hyp})."
        )
        user_prompt = prompt_templates.PROPAGATE_USER_TEMPLATE.format(
            ancestor_context=ancestor_context,
            children_insights=str(meta.get("children_insights") or ""),
        )
        synthesized = _invoke_text(
            ctx,
            "arbor-propagate",
            prompt_templates.PROPAGATE_SYSTEM_PROMPT,
            user_prompt,
        ).strip()
        ctx.record("arbor-propagate", {"ancestor_id": ancestor_id, "insight": synthesized})
        return DiagnosisReport(
            parent_snapshot_id=parent.snapshot_id,
            summary=f"Arbor propagate insight to {ancestor_id}",
            findings=(),
            plan=synthesized,
        )

    @staticmethod
    def _run_decide(parent, meta: dict[str, Any], ctx, max_attempts: int) -> DiagnosisReport:
        convergence_text = str(meta.get("convergence_intervention") or "").strip()
        convergence_block = (
            f"## Convergence Intervention\n{convergence_text}\n\n" if convergence_text else ""
        )
        user_prompt = prompt_templates.DECIDE_USER_TEMPLATE.format(
            round_idx=int(meta.get("round_idx", 1)),
            completed_cycles=int(meta.get("completed_cycles", 0)),
            max_cycles=int(meta.get("max_cycles", 20)),
            remaining_attempts=int(meta.get("remaining_attempts", 0)),
            primary_metric=str(meta.get("primary_metric") or "score"),
            metric_direction=str(meta.get("metric_direction") or "maximize"),
            trunk_score=meta.get("trunk_score"),
            val_trunk_score=meta.get("val_trunk_score"),
            round_outcomes=str(meta.get("round_outcomes") or "(none)"),
            merge_gate_summary=str(meta.get("merge_gate_summary") or "No candidate triggered the merge gate."),
            tree_compact=str(meta.get("tree_compact") or ""),
            convergence_block=convergence_block,
        )
        parsed, _ = _invoke_json_with_retry(
            ctx,
            "arbor-decide",
            prompt_templates.DECIDE_SYSTEM_PROMPT,
            user_prompt,
            max_attempts,
        )
        if parsed is None:
            payload = {"prune_nodes": [], "should_stop": False, "stop_reason": ""}
        else:
            prunes = []
            for item in parsed.get("prune_nodes") or ():
                if isinstance(item, dict) and str(item.get("node_id") or "").strip():
                    prunes.append(
                        {
                            "node_id": str(item["node_id"]).strip(),
                            "reason": str(item.get("reason") or "Falsified by Train/Merge evidence").strip(),
                        }
                    )
            payload = {
                "prune_nodes": prunes,
                "should_stop": bool(parsed.get("should_stop", False)),
                "stop_reason": str(parsed.get("stop_reason") or "").strip(),
            }
        ctx.record("arbor-decide", payload)
        return DiagnosisReport(
            parent_snapshot_id=parent.snapshot_id,
            summary=f"Arbor round {meta.get('round_idx', 1)} decide",
            findings=(),
            plan=json.dumps(payload, ensure_ascii=False),
        )
