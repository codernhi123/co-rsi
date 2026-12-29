# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ModularRSI Merge Analyzer extended readonly operator."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, ClassVar, Literal

from corsi.algorithm.modular_rsi import prompt_templates
from corsi.algorithm.modular_rsi.operators.diagnose._common import (
    effective_evidence_chars,
    effective_max_attempts,
    format_text_files,
    format_visible_files,
    invoke_text,
    is_placeholder_echo,
    normalize_analyzer_config,
    parse_json_object,
)
from corsi.contracts.models import DiagnosisReport


class ModularRSIMergeAnalyzer:
    """Extended readonly role auditing function merge opportunities for ModularRSI."""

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
            raise TypeError(f"Unsupported request type for ModularRSIMergeAnalyzer: {type(request).__name__}")
        parent = request["parent"]
        module = str(request.get("module") or "harness")
        evidence_budget = effective_evidence_chars(request.get("max_evidence_chars"), ctx, self.max_evidence_chars)
        max_attempts = effective_max_attempts(request.get("analyzer_max_attempts"), ctx, self.max_attempts)
        override_files = request.get("current_module_files")
        if isinstance(override_files, dict) and override_files:
            module_files = format_text_files(
                {str(k): str(v) for k, v in override_files.items()},
                max(1000, evidence_budget // 2),
            )
        else:
            module_files = format_visible_files(
                parent,
                max(1000, evidence_budget // 2),
                allowed_paths=list(request.get("module_files") or ()),
            )
        user_msg = prompt_templates.FUNCTION_MERGE_ANALYZE_USER_TEMPLATE.format(
            module=module,
            module_files=module_files,
            diff_text=str(request.get("diff_text") or "(none)"),
        )
        parsed: dict[str, Any] | None = None
        for idx in range(max(1, max_attempts)):
            call_name = "merge-analyze" if idx == 0 else f"merge-analyze-retry-{idx}"
            reply = invoke_text(ctx, call_name, prompt_templates.FUNCTION_MERGE_ANALYZE_SYSTEM_PROMPT, user_msg)
            parsed = parse_json_object(reply)
            if parsed is not None:
                break
        merge_plan = str((parsed or {}).get("merge_plan") or "").strip()
        plan_valid = bool(merge_plan) and not is_placeholder_echo(merge_plan)
        needs_merge = bool(parsed and parsed.get("needs_merge") is True and plan_valid)
        summary = f"Function merge audit for {module}: needs_merge={needs_merge}"
        return DiagnosisReport(
            parent_snapshot_id=parent.snapshot_id,
            summary=summary,
            plan=json.dumps(
                {"mode": "merge_analyze", "needs_merge": needs_merge, "merge_plan": merge_plan},
                ensure_ascii=False,
            ),
        )
