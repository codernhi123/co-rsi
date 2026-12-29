# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ModularRSI Proposal Clusterer extended readonly operator."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, ClassVar, Literal

from corsi.algorithm.modular_rsi import prompt_templates
from corsi.algorithm.modular_rsi.operators.diagnose._common import (
    effective_max_attempts,
    invoke_text,
    normalize_attempts_config,
    parse_json_object,
)
from corsi.contracts.models import DiagnosisReport


class ModularRSIProposalClusterer:
    """Extended readonly role checking whether two ModularRSI proposals share root cause."""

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
            raise TypeError(f"Unsupported request type for ModularRSIProposalClusterer: {type(request).__name__}")
        parent_id = request["parent"].snapshot_id
        module = str(request.get("module") or "harness")
        max_attempts = effective_max_attempts(request.get("analyzer_max_attempts"), ctx, self.max_attempts)
        user_msg = prompt_templates.CLUSTER_SAME_USER_TEMPLATE.format(
            module=module,
            delta=str(request.get("delta") or ""),
            hypothesis=str(request.get("hypothesis") or ""),
            proposal_id=str(request.get("proposal_id") or ""),
            p_delta=str(request.get("p_delta") or ""),
            p_hypothesis=str(request.get("p_hypothesis") or ""),
        )
        same: bool | None = None
        reason = ""
        for idx in range(max(1, max_attempts)):
            call_name = "cluster-same" if idx == 0 else f"cluster-same-retry-{idx}"
            reply = invoke_text(ctx, call_name, prompt_templates.CLUSTER_SAME_SYSTEM_PROMPT, user_msg)
            parsed = parse_json_object(reply)
            if isinstance(parsed, dict) and isinstance(parsed.get("same"), bool):
                same = bool(parsed.get("same"))
                reason = str(parsed.get("reason") or "").strip()
                break
            upper = reply.strip().upper()
            if upper.startswith("YES"):
                same = True
                reason = reply.strip()[:300]
                break
            if upper.startswith("NO"):
                same = False
                reason = reply.strip()[:300]
                break

        summary = f"Cluster comparison against {request.get('proposal_id')}: same={same}"
        return DiagnosisReport(
            parent_snapshot_id=parent_id,
            summary=summary,
            plan=json.dumps({"mode": "cluster_same", "same": same, "reason": reason}, ensure_ascii=False),
        )
