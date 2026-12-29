# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Arbor Decider readonly operator (prune / stop decisions after merge gate)."""

from __future__ import annotations

import json
from typing import Any, ClassVar, Literal

from corsi.algorithm.arbor import prompt_templates
from corsi.algorithm.arbor.operators.diagnose._llm import invoke_json_with_retry
from corsi.contracts.models import DiagnosisReport, OperatorContext
from corsi.substrate.configuration import fields, integer


class ArborDecider:
    """Decide which hypothesis branches to prune and whether to stop Arbor search."""

    permission: ClassVar[Literal["readonly"]] = "readonly"
    execution_mode: ClassVar[Literal["in_process", "subprocess"]] = "subprocess"
    writes_insights: ClassVar[bool] = False
    required_capabilities: ClassVar[tuple[str, ...]] = ("llm",)
    implementation_dependencies = (prompt_templates,)
    retry_safe = False
    train_only_context = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        del base_dir
        result = fields(config, dict(max_attempts=3))
        integer(result["max_attempts"], "max_attempts", 1)
        return result

    def __init__(self, max_attempts: int = 3) -> None:
        self.max_attempts = max(1, int(max_attempts))

    def run(self, request: Any, ctx: OperatorContext) -> DiagnosisReport:
        req = request if isinstance(request, dict) else {}
        parent = req.get("parent")
        parent_snapshot_id = str(getattr(parent, "snapshot_id", "") or req.get("parent_snapshot_id") or "")
        round_idx = int(req.get("round_idx") or 1)
        max_attempts = int(
            req.get("coordinator_max_attempts")
            if req.get("coordinator_max_attempts") is not None
            else self.max_attempts
        )
        convergence_text = str(req.get("convergence_intervention") or "").strip()
        convergence_block = (
            f"## Convergence Intervention\n{convergence_text}\n\n" if convergence_text else ""
        )
        user_prompt = prompt_templates.DECIDE_USER_TEMPLATE.format(
            round_idx=round_idx,
            completed_cycles=int(req.get("completed_cycles") or 0),
            max_cycles=int(req.get("max_cycles") or 20),
            remaining_attempts=int(req.get("remaining_attempts") or 0),
            primary_metric=str(req.get("primary_metric") or "score"),
            metric_direction=str(req.get("metric_direction") or "maximize"),
            trunk_score=req.get("trunk_score"),
            val_trunk_score=req.get("val_trunk_score"),
            round_outcomes=str(req.get("round_outcomes") or "(none)"),
            merge_gate_summary=str(req.get("merge_gate_summary") or "No candidate triggered the merge gate."),
            tree_compact=str(req.get("tree_compact") or ""),
            convergence_block=convergence_block,
        )
        parsed, _ = invoke_json_with_retry(
            ctx,
            "arbor-decide",
            prompt_templates.DECIDE_SYSTEM_PROMPT,
            user_prompt,
            max_attempts,
        )
        if parsed is None:
            payload: dict[str, Any] = {"prune_nodes": [], "should_stop": False, "stop_reason": ""}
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
        if ctx.record is not None:
            ctx.record("arbor-decide", payload)
        return DiagnosisReport(
            parent_snapshot_id=parent_snapshot_id,
            summary=f"Arbor round {round_idx} decide",
            findings=(),
            plan=json.dumps(payload, ensure_ascii=False),
        )
