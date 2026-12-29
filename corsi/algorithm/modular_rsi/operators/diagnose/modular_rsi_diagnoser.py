# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ModularRSI Contrast Diagnoser DiagnoseOperator."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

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
from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnoseInput, DiagnosisReport


class ModularRSIContrastDiagnoser(DiagnoseOperator):
    """Managed DiagnoseOperator for ModularRSI contrastive failure diagnosis."""

    implementation_dependencies = (prompt_templates,)
    retry_safe = False
    required_capabilities = ("model",)
    train_only_context = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        del base_dir
        return normalize_analyzer_config(config)

    def __init__(self, max_evidence_chars: int = 24000, max_attempts: int = 3) -> None:
        self.max_evidence_chars = max_evidence_chars
        self.max_attempts = max_attempts

    def run(self, request: DiagnoseInput, ctx: Any) -> DiagnosisReport:
        if not isinstance(request, DiagnoseInput):
            raise TypeError(f"Unsupported request type for ModularRSIContrastDiagnoser: {type(request).__name__}")
        notes = dict(request.stage_notes) if isinstance(request.stage_notes, Mapping) else {}
        if request.focus_paths and not notes.get("module_files"):
            notes["module_files"] = tuple(request.focus_paths)
        return self._run_contrast(request.parent, notes, ctx)

    def diagnose(self, parent: Any, rollout: Any, ctx: Any) -> DiagnosisReport:
        del rollout
        return self.run(DiagnoseInput(parent=parent), ctx)

    def _run_contrast(self, parent: Any, notes: Mapping[str, Any], ctx: Any) -> DiagnosisReport:
        module = str(notes.get("module") or "harness")
        task_id = str(notes.get("task_id") or "")
        bucket = str(notes.get("bucket") or "mixed")
        contrast_source = str(notes.get("contrast_source") or "none")
        pass_block = str(notes.get("pass_block") or "(no passing roll available; perform single-sided diagnosis)")
        fail_block = str(notes.get("fail_block") or "(no failure summary)")
        pass_origin = " (from Trajectory Memory)" if contrast_source == "trajectory_memory" else ""
        evidence_budget = effective_evidence_chars(notes.get("max_evidence_chars"), ctx, self.max_evidence_chars)
        max_attempts = effective_max_attempts(notes.get("analyzer_max_attempts"), ctx, self.max_attempts)
        module_files = format_visible_files(
            parent,
            max(1000, evidence_budget // 2),
            allowed_paths=list(notes.get("module_files") or ()),
        )
        lens = prompt_templates.module_lens(module)
        user_msg = prompt_templates.CONTRAST_USER_TEMPLATE.format(
            module=module,
            scope=lens.get("scope", ""),
            boundary=lens.get("boundary", ""),
            yardstick=lens.get("yardstick", ""),
            probes=lens.get("probes", ""),
            module_files=module_files,
            task_id=task_id,
            bucket=bucket,
            contrast_source=contrast_source,
            pass_origin=pass_origin,
            pass_block=pass_block,
            fail_block=fail_block,
        )

        parsed: dict[str, Any] | None = None
        status = PARSE_FAILED
        last_reply = ""
        for idx in range(max(1, max_attempts)):
            prompt = user_msg if idx == 0 else (
                user_msg + "\n\n[FORMAT REMINDER] Return ONLY one valid <contrast_finding> JSON block."
            )
            call_name = "contrast" if idx == 0 else f"contrast-retry-{idx}"
            last_reply = invoke_text(ctx, call_name, prompt_templates.CONTRAST_SYSTEM_PROMPT, prompt)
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
                "note": "contrast finding block unparseable",
            }
        else:
            finding = {
                "task": str(parsed.get("task") or task_id),
                "is_culprit": bool(parsed.get("is_culprit", False)),
                "locked_module": str(parsed.get("locked_module") or module),
                "fixable_now": bool(parsed.get("fixable_now", parsed.get("is_culprit", False))),
                "divergence": str(parsed.get("divergence") or "").strip(),
                "would_change_outcome": str(parsed.get("would_change_outcome") or "").strip(),
                "suggested_change": str(parsed.get("suggested_change") or "").strip(),
                "other_module": str(parsed.get("other_module") or "").strip(),
                "parse_status": status,
            }

        summary = f"Contrastive diagnosis for {module}/{task_id}: is_culprit={finding.get('is_culprit')}"
        return DiagnosisReport(
            parent_snapshot_id=parent.snapshot_id,
            summary=summary,
            plan=json.dumps(
                {"mode": "contrast", "finding": finding, "raw_reply": last_reply[:2000]},
                ensure_ascii=False,
            ),
        )
