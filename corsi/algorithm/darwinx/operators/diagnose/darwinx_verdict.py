# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DarwinX reasoned verdict readonly operator."""

from __future__ import annotations

import json
from typing import Any, ClassVar, Literal

from corsi.algorithm.darwinx import prompt_templates
from corsi.algorithm.darwinx.operators.diagnose._llm import invoke_json_with_retry
from corsi.contracts.models import DiagnosisReport, OperatorContext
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


class DarwinXVerdictJudge:
    """Managed readonly operator issuing reasoned PROMOTE/ARCHIVE/REJECT/POISON verdicts."""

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
        max_attempts = int(
            req["proposer_max_attempts"]
            if req.get("proposer_max_attempts") is not None
            else self.max_attempts
        )
        user_prompt = prompt_templates.REASONED_VERDICT_USER_TEMPLATE.format(
            variant_kind=str(req.get("variant_kind") or "ADDITIVE"),
            surface=str(req.get("surface") or "unknown"),
            k_samples=int(req.get("k_samples") or 1),
            net_gain=req.get("net_gain", 0.0),
            bounded_regression=req.get("bounded_regression", 0.0),
            regression_tolerance=req.get("regression_tolerance", 0.0),
            complexity_block=str(req.get("complexity_block") or ""),
            task_deltas_block=str(req.get("task_deltas_block") or "(none)"),
            diff_summary=str(req.get("diff_summary") or "(no diff)")[:2000],
            analysis_summary=str(req.get("analysis_summary") or "(none)")[:1500],
            collective_knowledge_block=str(req.get("collective_knowledge_block") or "")[:3000],
        )

        def _valid_verdict(obj: dict[str, Any]) -> bool:
            raw_dec = str(obj.get("decision") or "").strip().upper()
            return raw_dec in _VERDICT_NORMALIZE

        parsed, raw_reply = invoke_json_with_retry(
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
                    "surface": str(req.get("surface") or ""),
                }
        if not payload["available"]:
            payload["raw_reply"] = raw_reply[:300]
        if ctx.record is not None:
            ctx.record("darwinx-verdict", payload)
        return DiagnosisReport(
            parent_snapshot_id=parent_snapshot_id,
            summary=f"DarwinX verdict: {payload.get('decision', 'FALLBACK')}",
            findings=(),
            plan=json.dumps(payload, ensure_ascii=False),
        )
