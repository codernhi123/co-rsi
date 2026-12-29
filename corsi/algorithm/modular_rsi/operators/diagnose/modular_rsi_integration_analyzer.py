# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ModularRSI Integration Analyzer extended readonly operator."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, ClassVar, Literal

from corsi.algorithm.modular_rsi import prompt_templates
from corsi.algorithm.modular_rsi.operators.diagnose._common import (
    effective_max_attempts,
    invoke_text,
    is_placeholder_echo,
    normalize_attempts_config,
    parse_json_object,
)
from corsi.contracts.models import DiagnosisReport


class ModularRSIIntegrationAnalyzer:
    """Extended readonly role checking cross-module integration conflicts for ModularRSI."""

    permission: ClassVar[Literal["readonly"]] = "readonly"
    execution_mode: ClassVar[Literal["in_process", "subprocess"]] = "subprocess"
    writes_insights: ClassVar[bool] = False
    required_capabilities: ClassVar[tuple[str, ...]] = ("llm",)
    retry_safe = False
    train_only_context = True
    implementation_dependencies = (prompt_templates,)

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        del base_dir
        return normalize_attempts_config(config)

    def __init__(self, max_attempts: int = 3) -> None:
        self.max_attempts = max_attempts

    def run(self, request: dict[str, Any], ctx: Any) -> DiagnosisReport:
        if not isinstance(request, Mapping):
            raise TypeError(f"Unsupported request type for ModularRSIIntegrationAnalyzer: {type(request).__name__}")
        parent_id = request["parent"].snapshot_id
        max_attempts = effective_max_attempts(request.get("analyzer_max_attempts"), ctx, self.max_attempts)
        user_msg = prompt_templates.INTEGRATION_ANALYZE_USER_TEMPLATE.format(
            module_diffs=str(request.get("module_diffs") or "(none)"),
            trajectories=str(request.get("trajectories") or "(none)"),
        )
        parsed: dict[str, Any] | None = None
        for idx in range(max(1, max_attempts)):
            call_name = "integration-analyze" if idx == 0 else f"integration-analyze-retry-{idx}"
            reply = invoke_text(ctx, call_name, prompt_templates.INTEGRATION_ANALYZE_SYSTEM_PROMPT, user_msg)
            parsed = parse_json_object(reply)
            if parsed is not None:
                break
        if parsed is None:
            parsed = {
                "has_conflict": False,
                "addressed": "",
                "interaction": "",
                "new_capability": "no",
                "repair_plan": "",
            }
        raw_new_cap = str(parsed.get("new_capability") or "no").strip().lower()
        forbids_new_cap = raw_new_cap != "no"
        repair_plan = str(parsed.get("repair_plan") or "").strip()
        plan_valid = bool(repair_plan) and not is_placeholder_echo(repair_plan)
        has_conflict = bool(parsed.get("has_conflict", False)) and plan_valid and not forbids_new_cap
        summary = f"Cross-module integration analysis: has_conflict={has_conflict}"
        return DiagnosisReport(
            parent_snapshot_id=parent_id,
            summary=summary,
            plan=json.dumps(
                {
                    "mode": "integration_analyze",
                    "has_conflict": has_conflict,
                    "addressed": str(parsed.get("addressed") or "").strip(),
                    "interaction": str(parsed.get("interaction") or "").strip(),
                    "new_capability": raw_new_cap or "no",
                    "repair_plan": "" if forbids_new_cap else repair_plan,
                },
                ensure_ascii=False,
            ),
        )
