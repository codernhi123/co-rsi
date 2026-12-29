# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Arbor Planner DiagnoseOperator (OBSERVE / IDEATE / SELECT)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from corsi.algorithm.arbor import prompt_templates
from corsi.algorithm.arbor.operators.diagnose._llm import format_visible_files, invoke_json_with_retry
from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnoseInput, DiagnosisReport, DiagnosticFinding
from corsi.substrate.configuration import fields, integer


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


class ArborPlanner(DiagnoseOperator):
    """Managed Arbor Planner covering OBSERVE, IDEATE, and SELECT stages."""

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
            raise TypeError(f"ArborPlanner requires DiagnoseInput, got {type(request).__name__}")
        parent = request.parent
        notes: Mapping[str, Any] = request.stage_notes if isinstance(request.stage_notes, Mapping) else {}
        cfg: Mapping[str, Any] = getattr(ctx, "config", None) or {}

        def _get(key: str, default: Any = None) -> Any:
            if key in notes and notes[key] is not None:
                return notes[key]
            if key in cfg and cfg[key] is not None:
                return cfg[key]
            return default

        max_attempts = int(_get("coordinator_max_attempts", self.max_attempts))
        skills_enabled = bool(_get("skills_enabled", True))
        ideate_guide = (
            prompt_templates.IDEA_DRAFTING_SKILL
            if skills_enabled
            else prompt_templates.FREEFORM_IDEATE_GUIDE
        )
        max_depth = notes.get("max_tree_depth", cfg.get("max_tree_depth"))
        depth_desc = str(max_depth) if max_depth is not None else "unlimited"
        convergence_text = str(_get("convergence_intervention", "")).strip()
        convergence_block = (
            f"## Convergence Intervention\n{convergence_text}\n\n" if convergence_text else ""
        )

        budget = int(_get("max_evidence_chars", self.max_evidence_chars))
        file_budget = max(1200, budget // 3)
        evidence_budget = max(1200, budget - file_budget)
        trunk_files = format_visible_files(parent, file_budget)
        train_evidence = str(_get("train_evidence", "(no Train failure evidence available)"))
        if len(train_evidence) > evidence_budget:
            train_evidence = train_evidence[:evidence_budget] + "\n...[truncated]"

        round_idx = int(_get("round_idx", 1))
        user_prompt = prompt_templates.COORDINATOR_PLAN_USER_TEMPLATE.format(
            objective=str(_get("objective", "Improve reusable task solving on Train evidence.")),
            round_idx=round_idx,
            completed_cycles=int(_get("completed_cycles", 0)),
            max_cycles=int(_get("max_cycles", 20)),
            remaining_attempts=int(_get("remaining_attempts", 1)),
            max_tree_depth_desc=depth_desc,
            flat_tree_mode=bool(_get("flat_tree_mode", False)),
            branching_factor=int(_get("branching_factor", 3)),
            slot_budget=int(_get("slot_budget", 1)),
            primary_metric=str(_get("primary_metric", "score")),
            metric_direction=str(_get("metric_direction", "maximize")),
            merge_threshold=_get("merge_threshold", 0.05),
            merge_threshold_mode=str(_get("merge_threshold_mode", "absolute")),
            ideate_guide=ideate_guide,
            tree_compact=str(_get("tree_compact", "")),
            tree_constraints=str(_get("tree_constraints", "")),
            convergence_block=convergence_block,
            trunk_files=trunk_files,
            train_evidence=train_evidence,
        )

        parsed, raw_reply = invoke_json_with_retry(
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
            f"Arbor round {round_idx} plan: "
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
