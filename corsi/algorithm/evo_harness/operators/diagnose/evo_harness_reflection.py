# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Train-only execution reflection and candidate skill proposal for Evo-Harness."""

from __future__ import annotations

import json

from corsi.algorithm.evo_harness import prompt_templates
from corsi.algorithm.evo_harness.config import PLAN
from corsi.algorithm.evo_harness.shared import (
    build_eval_feedback,
    compress_trajectory,
    evidence_rows,
    extract_trajectory_signals,
    format_existing_skills_section,
    format_signals,
    parse_proposal,
    parse_skills,
    task_instruction_text,
    truncate,
)
from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnosisReport
from corsi.orchestration.worker_capability import invoke_worker
from corsi.substrate.configuration import fields


def _invoke_text(ctx, name: str, system_prompt: str, user_message: str) -> str:
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_message},
    ]
    if ctx.record is None:
        raise ValueError("Managed model and artifact capabilities are required")
    ctx.record(f"{name}-input", {"messages": messages})
    output, _ = invoke_worker(ctx, f"{name}-response", messages=messages, error_artifact=f"{name}-error")
    return output


class EvoHarnessReflector(DiagnoseOperator):
    """Reflect on completed Train executions and emit candidate topic proposals + failure summaries."""

    implementation_dependencies = (prompt_templates,)
    retry_safe = False
    required_capabilities = ("model",)
    train_only_context = True
    provided_plan_formats = (PLAN,)

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(config, {})

    def run(self, request, ctx):
        rollout = getattr(request, "rollout", None)
        report = getattr(rollout, "report", rollout)
        notes = getattr(request, "stage_notes", None) or {}
        return self.diagnose(
            request.parent,
            report,
            ctx,
            evo_harness=notes.get("evo_harness"),
            train_inputs=getattr(request, "train_inputs", None),
        )

    @staticmethod
    def diagnose(parent, rollout, ctx, *, evo_harness=None, train_inputs=None):
        if evo_harness is None:
            raise ValueError("EvoHarnessReflector requires evo_harness config in stage_notes")
        config = evo_harness
        train_inputs = {} if train_inputs is None else train_inputs
        primary_metric = ctx.config["primary_metric"]
        threshold = config["success_threshold"]
        feedback_level = config["feedback_level"]
        do_propose = config["do_propose"]
        evolve_all = config["evolve_all"]
        max_evidence_chars = config["max_evidence_chars"]

        existing_skills = parse_skills(parent.files)
        existing_skills_section = format_existing_skills_section(existing_skills)

        rows = evidence_rows(rollout)
        proposals: list[dict] = []
        failed_summaries: list[dict] = []

        traj_limit = 3000 if feedback_level == "full" else 2000
        if max_evidence_chars is not None:
            traj_limit = min(traj_limit, max_evidence_chars)

        for idx, row in enumerate(rows):
            task_id = str(row.get("task_id", f"task-{idx}"))
            status = row.get("status", "unknown")
            score = (row.get("scores") or {}).get(primary_metric)
            passed = status == "graded" and isinstance(score, (int, float)) and score > threshold

            signals = extract_trajectory_signals(row.get("trace"))
            compressed = compress_trajectory(row.get("trace"), str(row.get("output") or ""), max_chars=traj_limit)
            eval_text = build_eval_feedback(
                row,
                primary_metric=primary_metric,
                passed=passed,
                feedback_level=feedback_level,
            )
            if max_evidence_chars is not None:
                eval_text = truncate(eval_text, max_evidence_chars)
            instruction = truncate(task_instruction_text(train_inputs.get(task_id, "")), 500)

            feedback_analysis = ""
            proposal = None
            if do_propose and (not passed or evolve_all):
                if not passed:
                    sys_prompt = prompt_templates.PROPOSE_FAIL_SYSTEM_PROMPT
                    user_prompt = prompt_templates.ANALYZE_AND_PROPOSE_FAIL_PROMPT.format(
                        eval_result=eval_text,
                        task_instruction=instruction or "(unavailable)",
                        trajectory_signals=format_signals(signals),
                        compressed_trajectory="(omitted in minimal feedback mode)"
                        if feedback_level == "minimal"
                        else compressed,
                        existing_skills_section=existing_skills_section,
                    )
                else:
                    sys_prompt = prompt_templates.PROPOSE_PASS_SYSTEM_PROMPT
                    user_prompt = prompt_templates.ANALYZE_AND_PROPOSE_PASS_PROMPT.format(
                        task_instruction=instruction or "(unavailable)",
                        trajectory_signals=format_signals(signals),
                        compressed_trajectory="(omitted in minimal feedback mode)"
                        if feedback_level == "minimal"
                        else compressed,
                        existing_skills_section=existing_skills_section,
                    )

                resp = _invoke_text(ctx, f"evo-harness-reflect-{idx}", sys_prompt, user_prompt)
                feedback_analysis = resp
                proposal = parse_proposal(resp, task_id)
                if proposal is not None:
                    proposals.append(proposal)

            if not passed:
                proposal_summary = (
                    f"{proposal['name']}: {proposal['description']}" if proposal is not None else ""
                )
                failed_summaries.append(
                    {
                        "task_id": task_id,
                        "eval_result": eval_text,
                        "trajectory_signals": signals,
                        "compressed_trajectory": compressed,
                        "feedback_analysis": feedback_analysis,
                        "proposal_summary": proposal_summary,
                    }
                )

        plan = {
            "schema": PLAN,
            "proposals": proposals,
            "failed_summaries": failed_summaries,
            "n_tasks": len(rows),
            "n_failed": len(failed_summaries),
        }
        return DiagnosisReport(parent.snapshot_id, json.dumps(plan, ensure_ascii=False))
