# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ModularRSI Diff Reviewer extended readonly operator."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, ClassVar, Literal

from corsi.algorithm.modular_rsi import prompt_templates
from corsi.algorithm.modular_rsi.operators.diagnose._common import (
    effective_max_attempts,
    invoke_text,
    normalize_attempts_config,
    parse_review_verdict,
)
from corsi.contracts.models import DiagnosisReport


class ModularRSIDiffReviewer:
    """Extended readonly role performing reward-blind diff review for ModularRSI."""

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
            raise TypeError(f"Unsupported request type for ModularRSIDiffReviewer: {type(request).__name__}")
        parent_id = request["parent"].snapshot_id
        module = str(request.get("module") or "harness")
        intent = str(request.get("intent") or "(no stated intent)")
        diff_text = str(request.get("diff_text") or "(empty diff)")
        trajectories = str(request.get("reward_blind_trajectories") or "(none)")
        max_attempts = effective_max_attempts(request.get("analyzer_max_attempts"), ctx, self.max_attempts)
        user_msg = prompt_templates.DIFF_REVIEW_USER_TEMPLATE.format(
            module=module,
            intent=intent,
            diff_text=diff_text,
            trajectory_summaries=trajectories,
        )
        verdict: dict[str, str] | None = None
        for idx in range(max(1, max_attempts)):
            prompt = user_msg if idx == 0 else (
                user_msg
                + "\n\n[FORMAT REMINDER] Return ONLY valid JSON with decision, "
                "reject_class, reason, repair_brief."
            )
            call_name = "diff-review" if idx == 0 else f"diff-review-retry-{idx}"
            reply = invoke_text(ctx, call_name, prompt_templates.DIFF_REVIEW_SYSTEM_PROMPT, prompt)
            verdict = parse_review_verdict(reply)
            if verdict is not None:
                break

        summary = (
            f"Diff review for {module}: {verdict.get('decision')} ({verdict.get('reject_class')})"
            if verdict is not None
            else f"Diff review for {module}: skipped (parse failure)"
        )
        return DiagnosisReport(
            parent_snapshot_id=parent_id,
            summary=summary,
            plan=json.dumps(
                {"mode": "diff_review", "parsed": verdict is not None, "verdict": verdict},
                ensure_ascii=False,
            ),
        )
