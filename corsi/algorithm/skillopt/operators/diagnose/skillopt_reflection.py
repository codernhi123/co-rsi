# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Train-only reflection and epoch guidance for SkillOpt."""

import json
import random

from corsi.algorithm.skillopt.config import PLAN
from corsi.algorithm.skillopt.prompt_templates import load as load_prompt
from corsi.algorithm.skillopt.shared import (
    PatchError,
    bounded,
    evidence,
    patch_call,
    prompt,
    string_field,
    texts,
)
from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnosisReport
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.optimize import skill_patch
from corsi.orchestration.operator.shared.structured_prompt import invoke
from corsi.substrate.configuration import fields


class SkillOptDiagnose(DiagnoseOperator):
    implementation_dependencies = (load_prompt,)
    retry_safe = False
    required_capabilities = ("model",)
    train_only_context = True
    provided_plan_formats = (PLAN,)

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(config, {})

    def run(self, request, ctx):
        parent = request.parent
        rollout = getattr(request, "rollout", None)
        report = getattr(rollout, "report", rollout)
        notes = getattr(request, "stage_notes", None) or {}
        return self.diagnose(parent, report, ctx, stage_notes=notes)

    @classmethod
    def diagnose(cls, parent, rollout, ctx, *, stage_notes=None):
        notes = dict(stage_notes or {})
        report = rollout or {}
        cfg = ctx.config
        metric = cfg.get("primary_metric") or "score"
        reflection_minibatch_size = int(cfg.get("reflection_minibatch_size", 8))
        edit_budget = int(cfg.get("edit_budget", 4))
        success_threshold = float(cfg.get("success_threshold", 0.0))
        use_slow_update = bool(cfg.get("use_slow_update", True))
        use_meta_skill = bool(cfg.get("use_meta_skill", True))
        max_evidence_chars = cfg.get("max_evidence_chars")
        if max_evidence_chars is not None:
            max_evidence_chars = int(max_evidence_chars)
        files = texts(parent.files)
        phase = str(notes.get("phase") or cfg.get("phase") or "fast")
        meta_skill = str(notes.get("meta_skill") or "")
        step_buffer = list(notes.get("step_buffer") or ())
        data = dict(schema=PLAN, phase=phase, meta_skill=meta_skill)
        if phase == "fast":
            proposals = {source: [] for source in ("failure", "success")}
            rows, size = evidence(report), reflection_minibatch_size
            data["failure_summary"] = []
            try:
                batch_seed = cfg.get("batch_seed")
                seed = int(batch_seed) if batch_seed is not None else int(cfg.get("seed", 0) or 0)
                for source in proposals:
                    grouped = []
                    for row in rows:
                        succeeded = (
                            row["status"] == "graded"
                            and row["scores"][metric] > success_threshold
                        )
                        if succeeded == (source == "success"):
                            grouped.append(row)
                    random.Random(seed + (source == "success")).shuffle(grouped)
                    for offset in range(0, len(grouped), size):
                        group = grouped[offset:offset + size]
                        reply = invoke(
                            ctx,
                            f"skillopt-reflect-{offset}-{source}",
                            prompt("analyst_error" if source == "failure" else "analyst_success"),
                            dict(
                                files=files,
                                evidence=bounded(group, max_evidence_chars),
                                step_buffer=step_buffer,
                                meta_skill=data["meta_skill"],
                                budget=edit_budget,
                            ),
                        )
                        edits = patch_call(skill_patch.parse, reply, source)
                        summary = skill_patch.document(reply).get("failure_summary", [])
                        if source == "failure" and isinstance(summary, list):
                            data["failure_summary"].extend(summary)
                        if edits:
                            body = skill_patch.document(reply)
                            body = body.get("patch", body)
                            proposals.setdefault(source, []).append(
                                dict(edits=edits[:edit_budget], reasoning=body.get("reasoning", ""))
                            )
                data["proposals"] = proposals
            except PatchError as exc:
                data["invalid_patch"] = str(exc)
        elif phase == "slow":
            comparison = list(notes.get("comparison") or ())
            prev_id = notes.get("previous_epoch_id")
            state = getattr(ctx, "state", None)
            if prev_id and state is not None:
                previous_files = texts(state.view(prev_id).files)
            else:
                previous_files = dict(notes.get("previous_files") or {})
            details = dict(
                previous=previous_files,
                current=files,
                comparison=bounded(comparison, max_evidence_chars),
                previous_meta_skill=data["meta_skill"],
            )
            if use_meta_skill:
                reply = invoke(
                    ctx,
                    "skillopt-meta",
                    load_prompt("meta_skill"),
                    details,
                )
                data["meta_skill"] = string_field(reply, "meta_skill_content")
            if use_slow_update:
                reply = invoke(
                    ctx,
                    "skillopt-slow",
                    load_prompt("slow_update") + '\nCO-RSI output: return JSON {"guidance": '
                    '{"skills/path.md":"guidance text"}} for existing files instead of slow_update_content. '
                    'Do not include SLOW_UPDATE markers; the platform owns them.',
                    details,
                )
                guidance = skill_patch.document(reply).get("guidance")
                if not isinstance(guidance, dict) or any(
                    path not in files
                    or not isinstance(value, str)
                    or not value.strip()
                    or "\0" in value
                    or skill_patch.START in value
                    or skill_patch.END in value
                    for path, value in guidance.items()
                ):
                    raise InvalidOperatorOutput("SkillOpt slow guidance must map existing Skill paths to nonempty text")
                data["guidance"] = guidance
        else:
            raise InvalidOperatorOutput("Unknown SkillOpt phase")
        return DiagnosisReport(parent.snapshot_id, json.dumps(data, ensure_ascii=False))
