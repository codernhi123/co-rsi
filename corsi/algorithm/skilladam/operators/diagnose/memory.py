# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SkillAdam Momentum update operator (Diagnose stage) maintaining structured problem memory."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from corsi.algorithm.skilladam import momentum, prompt_templates
from corsi.algorithm.skilladam.config import (
    DEFAULT_FAILURE_TYPES,
    DEFAULT_METRIC_INTERPRETATION,
    DEFAULT_VENDOR_PROMPT,
)
from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnosisReport
from corsi.orchestration.worker_capability import invoke_worker
from corsi.substrate.configuration import fields


def _parse_actions(reply: str) -> list[dict[str, Any]]:
    cleaned = prompt_templates.strip_code_fence(reply)
    rows = json.loads(cleaned)
    if not isinstance(rows, list):
        raise ValueError("Expected a JSON array of momentum action updates")
    return [row for row in rows if isinstance(row, dict)]


def _decode_skill_text(snapshot, path: str | None) -> str:
    if not path:
        return ""
    entry = snapshot.files.get(path)
    if entry is None:
        return ""
    raw = entry.content if hasattr(entry, "content") else entry
    if not isinstance(raw, (bytes, bytearray)):
        return ""
    try:
        return bytes(raw).decode("utf-8")
    except UnicodeDecodeError:
        return ""


class IssueTracker(DiagnoseOperator):
    """Update SkillAdam MomentumTracker memory after each paired Train gate decision."""

    implementation_dependencies = (momentum, prompt_templates)
    required_capabilities = ("model",)
    train_only_context = True

    @staticmethod
    def normalize_config(config, *, base_dir):
        return fields(config or {}, {})

    def run(self, request, ctx):
        notes = dict(getattr(request, "stage_notes", None) or {})
        focus_paths = tuple(getattr(request, "focus_paths", ()) or ())
        if focus_paths and not notes.get("path"):
            notes["path"] = focus_paths[0]
        return self.diagnose(request.parent, request.rollout, ctx, stage_notes=notes)

    def diagnose(self, parent, rollout, ctx, *, stage_notes=None):  # noqa: PLR6301
        del rollout
        if stage_notes is not None:
            data = dict(stage_notes)
        else:
            raw_inputs = getattr(ctx, "inputs", None)
            data = dict(raw_inputs) if isinstance(raw_inputs, Mapping) else {}
        step = int(data.get("step", 0))
        accepted = bool(data.get("accepted", False))
        gains = data.get("gains") if isinstance(data.get("gains"), Mapping) else {}
        patch_info = data.get("patch") if isinstance(data.get("patch"), Mapping) else {}
        proposed_patch = str(patch_info.get("patch") or "")
        proposal_reasoning = str(patch_info.get("reasoning") or "")
        trajectories = list(data.get("trajectories") or ())

        tracker = momentum.MomentumTracker.from_dict(data.get("memory"))
        tracker.set_iteration(step)

        current_skill = str(data.get("current_skill") or "") or _decode_skill_text(parent, data.get("path"))
        messages = prompt_templates.build_momentum_messages(
            current_skill=current_skill,
            tracker_state_text=tracker.render_for_agent_input(),
            trajectories=trajectories,
            proposed_patch=proposed_patch,
            proposal_reasoning=proposal_reasoning,
            accepted=accepted,
            gains=gains,
            vendor_prompt=str(data.get("vendor_prompt") or DEFAULT_VENDOR_PROMPT),
            metric_interpretation=str(data.get("metric_interpretation") or DEFAULT_METRIC_INTERPRETATION),
            failure_types=list(data.get("failure_types") or DEFAULT_FAILURE_TYPES),
        )

        if ctx.record is not None:
            ctx.record("skilladam-memory-input", {"messages": messages, "step": step})
        reply, _ = invoke_worker(
            ctx,
            "skilladam-memory-response",
            messages=messages,
            error_artifact="skilladam-memory-error",
        )

        try:
            actions = _parse_actions(reply)
        except ValueError as exc:
            if ctx.record is not None:
                ctx.record("skilladam-memory-parse-error", {"reason": str(exc)})
            actions = []

        applied_results: list[str] = []
        for action in actions:
            try:
                applied_results.append(tracker.apply_action(action))
            except ValueError as exc:
                applied_results.append(f"error:{exc}")

        tracker.fill_gate_result(accepted)
        if ctx.record is not None:
            ctx.record(
                "skilladam-memory-applied",
                {"step": step, "action_count": len(actions), "results": applied_results},
            )
        return DiagnosisReport(parent.snapshot_id, json.dumps(tracker.to_dict(), ensure_ascii=False))
