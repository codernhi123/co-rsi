# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Meta-Harness experience-driven diagnostic proposer operator."""

import asyncio
import json

from corsi.algorithm.meta_harness.experience_fs import render_experience_for_prompt
from corsi.algorithm.meta_harness.prompt_templates import (
    ANTI_OVERFITTING_RULES,
    ANTI_PARAMETER_TUNING_RULES,
    DIAGNOSE_SYSTEM_PROMPT,
    DIAGNOSE_USER_TEMPLATE,
    META_HARNESS_CORE_RULES,
    slot_focus_hint,
)
from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnosisReport, DiagnosticFinding
from corsi.substrate.configuration import fields, integer


def _format_parent_files(parent, max_chars):
    sections = []
    used = 0
    for path in sorted(parent.files):
        raw = parent.files[path]
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        block = f"# {path}\n{text}"
        remaining = max_chars - used
        if remaining <= 0:
            break
        if len(block) > remaining:
            block = block[:remaining] + "\n[truncated]"
        sections.append(block)
        used += len(block)
    return "\n\n".join(sections)


def _parse_json_reply(reply):
    if isinstance(reply, dict):
        return reply
    text = str(reply).strip()
    if "```json" in text:
        text = text.split("```json", 1)[1].split("```", 1)[0].strip()
    elif "```" in text:
        text = text.split("```", 1)[1].split("```", 1)[0].strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _invoke_messages(ctx, name, system_message, user_message):
    if ctx.record is None or ctx.llm is None:
        raise ValueError("Managed model and artifact capabilities are required")
    messages = [
        dict(role="system", content=system_message),
        dict(role="user", content=user_message),
    ]
    if callable(getattr(ctx.llm, "invoke", None)):
        response = asyncio.run(ctx.llm.invoke(messages=messages))
        raw = getattr(response, "content", response)
    elif callable(getattr(ctx.llm, "ask", None)):
        raw = ctx.llm.ask(f"{system_message}\n\n{user_message}")
    else:
        raise ValueError("Managed model client must provide invoke() or ask()")
    text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
    ctx.record(name, dict(system=system_message, user=user_message, reply=text))
    return text


class MetaHarnessDiagnose(DiagnoseOperator):
    """Analyze the Meta-Harness experience filesystem and produce a structured edit plan."""

    retry_safe = False
    required_capabilities = ("model",)
    train_only_context = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(config, dict(max_evidence_chars=30000, max_attempts=3))
        integer(result["max_evidence_chars"], "max_evidence_chars", 500)
        integer(result["max_attempts"], "max_attempts", 1)
        return result

    def __init__(self, max_evidence_chars=30000, max_attempts=3):
        self.max_evidence_chars = max_evidence_chars
        self.max_attempts = max_attempts

    @staticmethod
    def _invoke_json_with_retry(ctx, name, system_msg, user_msg, max_attempts):
        last_reply = ""
        for idx in range(max_attempts):
            call_name = name if idx == 0 else f"{name}-retry-{idx}"
            last_reply = _invoke_messages(ctx, call_name, system_msg, user_msg)
            parsed = _parse_json_reply(last_reply)
            if parsed is not None:
                return parsed, last_reply
        return None, last_reply

    def run(self, request, ctx):
        parent = request.parent
        rollout = getattr(request, "rollout", None)
        report = getattr(rollout, "report", rollout)
        stage_notes = dict(getattr(request, "stage_notes", None) or {})
        return self._diagnose_input(parent, report, ctx, stage_notes=stage_notes)

    def diagnose(self, parent, rollout, ctx):
        return self._diagnose_input(parent, rollout, ctx, stage_notes={})

    def _diagnose_input(self, parent, rollout, ctx, *, stage_notes):
        del rollout
        cfg = dict(getattr(ctx, "config", None) or {})
        experience = stage_notes.get("experience") or {}
        iteration = int(stage_notes.get("iteration", cfg.get("iteration", 1)))
        max_iterations = int(stage_notes.get("max_iterations", cfg.get("max_iterations", 1)))
        slot_index = int(stage_notes.get("slot_index", cfg.get("slot_index", 1)))
        candidates_per_iteration = int(
            stage_notes.get("candidates_per_iteration", cfg.get("candidates_per_iteration", 1))
        )
        recent_axes = list(stage_notes.get("recent_axes") or ())
        domain_profile = str(stage_notes.get("domain_profile") or cfg.get("domain_profile") or "general")
        info_mode = str(
            stage_notes.get("proposer_info_mode")
            or cfg.get("proposer_info_mode")
            or experience.get("info_mode", "full")
        )
        pareto_mode = str(
            stage_notes.get("pareto_mode")
            or cfg.get("pareto_mode")
            or experience.get("pareto_mode", "accuracy_cost")
        )
        primary_metric = str(stage_notes.get("primary_metric") or cfg.get("primary_metric") or "score")
        direction = str(
            stage_notes.get("direction") or cfg.get("direction") or experience.get("direction", "maximize")
        )
        parent_name = str(stage_notes.get("parent_name") or cfg.get("parent_name") or "root")
        anti_param = bool(stage_notes.get("anti_parameter_tuning", cfg.get("anti_parameter_tuning", True)))
        anti_overfit = bool(stage_notes.get("anti_overfitting", cfg.get("anti_overfitting", True)))
        raw_max_attempts = stage_notes.get("diagnose_max_attempts")
        if raw_max_attempts is None:
            raw_max_attempts = cfg.get("diagnose_max_attempts")
        max_attempts = int(self.max_attempts if raw_max_attempts is None else raw_max_attempts)

        frontier = experience.get("frontier") or {}
        best_info = frontier.get("_best") or {}
        best_score = best_info.get("score", "n/a")
        frontier_size = len(frontier.get("_pareto") or ())

        parent_budget = max(2000, self.max_evidence_chars // 3)
        exp_budget = max(2000, self.max_evidence_chars - parent_budget)
        parent_files = _format_parent_files(parent, parent_budget)
        experience_bundle = render_experience_for_prompt(experience, max_chars=exp_budget)

        user_prompt = DIAGNOSE_USER_TEMPLATE.format(
            core_rules=META_HARNESS_CORE_RULES,
            anti_param_rules=(ANTI_PARAMETER_TUNING_RULES + "\n") if anti_param else "",
            anti_overfit_rules=(ANTI_OVERFITTING_RULES + "\n") if anti_overfit else "",
            iteration=iteration,
            max_iterations=max_iterations,
            slot_index=slot_index,
            candidates_per_iteration=candidates_per_iteration,
            slot_focus=slot_focus_hint(slot_index, candidates_per_iteration, recent_axes),
            domain_profile=domain_profile,
            proposer_info_mode=info_mode,
            primary_metric=primary_metric,
            direction=direction,
            pareto_mode=pareto_mode,
            parent_name=parent_name,
            parent_snapshot_id=parent.snapshot_id,
            best_score=best_score,
            frontier_size=frontier_size,
            parent_files=parent_files,
            experience_bundle=experience_bundle,
        )

        parsed, raw_reply = self._invoke_json_with_retry(
            ctx, "meta-harness-diagnose", DIAGNOSE_SYSTEM_PROMPT, user_prompt, max_attempts
        )
        if parsed is None:
            parsed = dict(
                hypothesis="Improve general task handling based on observed Train failures.",
                axis="exploration",
                mechanism_axis="general",
                base_candidate=parent_name,
                failure_evidence=[raw_reply[:500] if raw_reply else "unstructured proposer output"],
                components=["general_improvement"],
                post_eval_takeaway="",
                changes="Apply targeted general improvements.",
                plan=raw_reply or "Apply general improvements to editable harness files.",
            )

        hypothesis = str(parsed.get("hypothesis") or "").strip() or "Improve harness mechanism."
        axis = str(parsed.get("axis") or "exploitation").strip().lower()
        if axis not in ("exploitation", "exploration"):
            axis = "exploitation"
        base_candidate = str(parsed.get("base_candidate") or parent_name).strip()
        changes = str(parsed.get("changes") or "").strip()
        plan = str(parsed.get("plan") or changes or hypothesis).strip()
        components = parsed.get("components")
        if not isinstance(components, list):
            components = []
        components = [str(item).strip() for item in components if str(item).strip()][:8]
        takeaway = str(parsed.get("post_eval_takeaway") or "").strip()

        raw_evidence = parsed.get("failure_evidence")
        if isinstance(raw_evidence, list):
            evidence_list = [str(item).strip() for item in raw_evidence if str(item).strip()]
        elif isinstance(raw_evidence, str) and raw_evidence.strip():
            evidence_list = [raw_evidence.strip()]
        else:
            evidence_list = [hypothesis]

        proposal_meta = dict(
            hypothesis=hypothesis,
            axis=axis,
            mechanism_axis=str(parsed.get("mechanism_axis") or "general").strip(),
            base_candidate=base_candidate,
            changes=changes,
            components=components,
            post_eval_takeaway=takeaway,
            proposer_info_mode=info_mode,
        )
        ctx.record("meta-harness-proposal", proposal_meta)

        findings = tuple(
            DiagnosticFinding(
                observation=item[:400],
                hypothesis=hypothesis[:400],
                task_ids=(),
                paths=tuple(sorted(parent.files)[:8]),
                components=tuple(components),
                insufficient_evidence="",
            )
            for item in evidence_list[:6]
        )
        full_plan = (
            f"HYPOTHESIS: {hypothesis}\n"
            f"AXIS: {axis} ({proposal_meta['mechanism_axis']})\n"
            f"BASE CANDIDATE: {base_candidate}\n"
            f"CHANGES: {changes}\n\n"
            f"IMPLEMENTATION PLAN:\n{plan}"
        )
        return DiagnosisReport(
            parent_snapshot_id=parent.snapshot_id,
            summary=hypothesis,
            findings=findings,
            plan=full_plan,
        )
