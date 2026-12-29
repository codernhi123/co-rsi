# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ModularRSI Efficiency Analyzer extended readonly operator."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, ClassVar, Literal

from corsi.algorithm.modular_rsi import prompt_templates
from corsi.algorithm.modular_rsi.operators.diagnose._common import (
    effective_evidence_chars,
    effective_max_attempts,
    format_visible_files,
    invoke_text,
    normalize_analyzer_config,
    parse_finding_json,
)
from corsi.algorithm.modular_rsi.state import PARSE_FAILED
from corsi.contracts.models import DiagnosisReport


class ModularRSIEfficiencyAnalyzer:
    """Extended readonly role analyzing wasteful episodes for ModularRSI."""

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
        return normalize_analyzer_config(config)

    def __init__(self, max_evidence_chars: int = 24000, max_attempts: int = 3) -> None:
        self.max_evidence_chars = max_evidence_chars
        self.max_attempts = max_attempts

    def run(self, request: dict[str, Any], ctx: Any) -> DiagnosisReport:
        if not isinstance(request, Mapping):
            raise TypeError(f"Unsupported request type for ModularRSIEfficiencyAnalyzer: {type(request).__name__}")
        parent = request["parent"]
        module = str(request.get("module") or "harness")
        task_id = str(request.get("task_id") or "")
        roll_block = str(request.get("roll_block") or "")
        evidence_budget = effective_evidence_chars(request.get("max_evidence_chars"), ctx, self.max_evidence_chars)
        max_attempts = effective_max_attempts(request.get("analyzer_max_attempts"), ctx, self.max_attempts)
        module_files = format_visible_files(
            parent,
            max(1000, evidence_budget // 2),
            allowed_paths=list(request.get("module_files") or ()),
        )
        lens = prompt_templates.module_lens(module)
        user_msg = prompt_templates.EFFICIENCY_USER_TEMPLATE.format(
            module=module,
            scope=lens.get("scope", ""),
            boundary=lens.get("boundary", ""),
            module_files=module_files,
            task_id=task_id,
            roll_block=roll_block,
        )

        parsed: dict[str, Any] | None = None
        status = PARSE_FAILED
        last_reply = ""
        for idx in range(max(1, max_attempts)):
            prompt = user_msg if idx == 0 else (
                user_msg + "\n\n[FORMAT REMINDER] Return ONLY one valid <contrast_finding> JSON block."
            )
            call_name = "efficiency" if idx == 0 else f"efficiency-retry-{idx}"
            last_reply = invoke_text(ctx, call_name, prompt_templates.EFFICIENCY_SYSTEM_PROMPT, prompt)
            parsed, status = parse_finding_json(last_reply)
            if parsed is not None:
                break

        if parsed is None:
            finding = {
                "task": task_id,
                "is_culprit": False,
                "locked_module": module,
                "fixable_now": False,
                "divergence": "",
                "would_change_outcome": "",
                "suggested_change": "",
                "other_module": "",
                "parse_status": PARSE_FAILED,
            }
        else:
            finding = {
                "task": str(parsed.get("task") or task_id),
                "is_culprit": bool(parsed.get("is_culprit", False)),
                "locked_module": str(parsed.get("locked_module") or module),
                "fixable_now": bool(parsed.get("fixable_now", parsed.get("is_culprit", False))),
                "divergence": str(parsed.get("divergence") or "").strip(),
                "would_change_outcome": str(parsed.get("would_change_outcome") or parsed.get("gap") or "").strip(),
                "suggested_change": str(parsed.get("suggested_change") or "").strip(),
                "other_module": str(parsed.get("other_module") or "").strip(),
                "parse_status": status,
            }

        summary = f"Efficiency diagnosis for {module}/{task_id}: is_culprit={finding.get('is_culprit')}"
        return DiagnosisReport(
            parent_snapshot_id=parent.snapshot_id,
            summary=summary,
            plan=json.dumps(
                {"mode": "efficiency", "finding": finding, "raw_reply": last_reply[:2000]},
                ensure_ascii=False,
            ),
        )
