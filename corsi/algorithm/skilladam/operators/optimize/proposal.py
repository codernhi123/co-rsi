# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SkillAdam Optimize operator supporting Stage 0 cold-start and iterative diff patching."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import PurePosixPath

from corsi.algorithm.skilladam import momentum, patch, prompt_templates, stage0
from corsi.algorithm.skilladam.config import (
    DEFAULT_FAILURE_TYPES,
    DEFAULT_METRIC_INTERPRETATION,
    DEFAULT_STAGE0_SECTIONS,
    DEFAULT_VENDOR_PROMPT,
)
from corsi.contracts.interfaces import OptimizeOperator
from corsi.contracts.models import DiagnosisReport, EditReceipt, EditTask
from corsi.orchestration.worker_capability import invoke_worker
from corsi.substrate.configuration import fields


def _target_skill_name(path: str) -> str:
    posix = PurePosixPath(path)
    parent_name = posix.parent.name
    if posix.name == "SKILL.md" and parent_name and parent_name not in (".", "skills"):
        return parent_name
    return ""


def _run_stage0(candidate, data: Mapping, ctx) -> None:
    path = str(data.get("path") or "")
    expected_skill_name = _target_skill_name(path)
    trajectories = list(data.get("trajectories") or ())
    attempts = max(1, int(data.get("stage0_attempts", 2)))
    max_words = data.get("stage0_max_words", 300)
    expected_sections = list(data.get("stage0_expected_sections") or DEFAULT_STAGE0_SECTIONS)
    vendor_prompt = str(data.get("vendor_prompt") or DEFAULT_VENDOR_PROMPT)
    metric_interpretation = str(data.get("metric_interpretation") or DEFAULT_METRIC_INTERPRETATION)
    domain_info = str(data.get("benchmark_domain_info") or "")

    previous_error = ""
    for attempt_idx in range(attempts):
        messages = prompt_templates.build_stage0_messages(
            trajectories=trajectories,
            vendor_prompt=vendor_prompt,
            metric_interpretation=metric_interpretation,
            domain_info=domain_info,
            expected_sections=expected_sections,
            max_words=max_words,
            previous_error=previous_error,
            skill_name=expected_skill_name,
        )
        if ctx.record is not None:
            ctx.record(f"skilladam-stage0-{attempt_idx}-input", {"messages": messages})
        reply, _ = invoke_worker(
            ctx,
            f"skilladam-stage0-{attempt_idx}-response",
            messages=messages,
            error_artifact=f"skilladam-stage0-{attempt_idx}-error",
        )
        try:
            draft = stage0.Stage0SkillDraft.from_raw_text(
                reply,
                expected_sections=expected_sections,
                max_words=max_words,
            )
        except stage0.Stage0ValidationError as exc:
            previous_error = str(exc)
            continue

        rendered = draft.render_skill_md(skill_name=expected_skill_name or None)
        if "\0" not in rendered and rendered.strip():
            candidate.write_bytes(path, rendered.encode("utf-8"))
            if ctx.record is not None:
                ctx.record(
                    "skilladam-stage0",
                    {
                        "applied": True,
                        "name": expected_skill_name or draft.metadata.name,
                        "attempts": attempt_idx + 1,
                    },
                )
            return
        previous_error = "Rendered Stage 0 skill was empty or contained NUL bytes."

    if ctx.record is not None:
        ctx.record("skilladam-stage0", {"applied": False, "reason": previous_error or "Stage 0 failed"})


def _run_iteration(candidate, data: Mapping, ctx) -> None:
    path = str(data.get("path") or "")
    original = candidate.read_bytes(path).decode("utf-8")
    max_attempts = max(1, int(data.get("patch_attempts", 3)))
    edit_budget = int(data.get("budget", 4))
    use_fallback = bool(data.get("patch_fallback", True))
    trajectories = list(data.get("trajectories") or ())
    tracker = momentum.MomentumTracker.from_dict(data.get("memory"))
    memory_md = tracker.render_memory()
    history = list(data.get("optimizer_history") or ())
    vendor_prompt = str(data.get("vendor_prompt") or DEFAULT_VENDOR_PROMPT)
    metric_interpretation = str(data.get("metric_interpretation") or DEFAULT_METRIC_INTERPRETATION)
    failure_types = list(data.get("failure_types") or DEFAULT_FAILURE_TYPES)

    previous_error = ""
    last_reasoning = ""
    for attempt_idx in range(max_attempts):
        messages = prompt_templates.build_iteration_messages(
            current_skill=original,
            skill_path=path,
            trajectories=trajectories,
            momentum_memory_md=memory_md,
            vendor_prompt=vendor_prompt,
            metric_interpretation=metric_interpretation,
            failure_types=failure_types,
            optimizer_history=history,
            edit_budget=edit_budget,
            previous_patch_error=previous_error,
        )
        if ctx.record is not None:
            ctx.record(f"skilladam-proposal-{attempt_idx}-input", {"messages": messages, "budget": edit_budget})
        reply, _ = invoke_worker(
            ctx,
            f"skilladam-proposal-{attempt_idx}-response",
            messages=messages,
            error_artifact=f"skilladam-proposal-{attempt_idx}-error",
        )
        if not reply.strip():
            break

        try:
            reasoning, diff_text = prompt_templates.parse_iteration_generation(reply)
        except ValueError as exc:
            previous_error = str(exc)
            continue

        last_reasoning = reasoning
        if not diff_text.strip():
            if ctx.record is not None:
                ctx.record(
                    "skilladam-patch",
                    {"patch": "", "reasoning": reasoning, "patch_mode": "empty", "reason": "Empty patch (valid no-op)"},
                )
            return

        try:
            report = patch.apply_with_report(original, diff_text, path, edit_budget, fallback=use_fallback)
            if not use_fallback and report.hunks_failed > 0:
                raise patch.PatchApplyError("; ".join(report.fail_diagnostics))
        except patch.PatchApplyError as exc:
            diag = patch.diagnose_patch_failure(original, diff_text, selected_path=path)
            previous_error = f"{exc}\n\nDetailed hunk diagnostics:\n{diag}"
            continue

        revised = report.text
        if "\0" not in revised and revised.strip() and revised != original:
            candidate.write_bytes(path, revised.encode("utf-8"))
            if ctx.record is not None:
                ctx.record(
                    "skilladam-patch",
                    {
                        "patch": diff_text,
                        "reasoning": reasoning,
                        "patch_mode": report.mode,
                        "hunks_total": report.hunks_total,
                        "hunks_strict": report.hunks_strict,
                        "hunks_intent": report.hunks_intent,
                        "hunks_failed": report.hunks_failed,
                    },
                )
            return
        previous_error = "Patch produced empty, unchanged, or invalid skill text."

    if ctx.record is not None:
        ctx.record(
            "skilladam-patch",
            {
                "patch": "",
                "reasoning": last_reasoning,
                "patch_mode": "failed",
                "reason": previous_error or "No proposal",
            },
        )


class SkillProposal(OptimizeOperator):
    """Generate Stage 0 cold-start skills or bounded iterative unified diffs inside Scope."""

    implementation_dependencies = (momentum, patch, prompt_templates, stage0)
    required_capabilities = ("model",)
    train_only_context = True

    @staticmethod
    def normalize_config(config, *, base_dir):
        return fields(config or {}, {})

    def edit(self, workspace, request, ctx):
        if isinstance(request, EditTask):
            feedback = "\n".join(request.feedback)
            summary = f"{request.instruction}\n{feedback}".strip()
            diagnosis = DiagnosisReport(parent_snapshot_id=workspace.parent_id, summary=summary)
            notes = dict(request.stage_notes or {})
            if request.focus_paths and not notes.get("path"):
                notes["path"] = request.focus_paths[0]
        else:
            diagnosis = request
            notes = {}
        self.optimize(workspace, diagnosis, ctx, stage_notes=notes)
        return EditReceipt(summary=diagnosis.summary[:200])

    def optimize(self, candidate, diagnosis, ctx, *, stage_notes=None):  # noqa: PLR6301
        del diagnosis
        if stage_notes is not None:
            data = dict(stage_notes)
        else:
            raw_inputs = getattr(ctx, "inputs", None)
            data = dict(raw_inputs) if isinstance(raw_inputs, Mapping) else {}
        mode = str(data.get("mode") or "iterate")
        if mode == "stage0":
            _run_stage0(candidate, data, ctx)
            return
        _run_iteration(candidate, data, ctx)
