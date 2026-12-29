# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DarwinX complementary & LLM-first parent selector backed by RunState queries."""

from __future__ import annotations

import json
from typing import Any

from corsi.algorithm.darwinx import prompt_templates
from corsi.algorithm.darwinx.operators.diagnose._llm import invoke_json_with_retry
from corsi.contracts.interfaces import SelectOperator
from corsi.contracts.models import ParentSelection, Selection
from corsi.orchestration.search.queries import complementary_parent_pairs


class DarwinXComplementarySelector(SelectOperator):
    """Select complementary retained parent pairs or perform LLM-first parent selection."""

    retry_safe = True
    execution_mode = "subprocess"
    required_capabilities = ("llm",)
    implementation_dependencies = (prompt_templates,)

    def __init__(self, max_attempts: int = 3) -> None:
        self.max_attempts = max(1, int(max_attempts))

    @staticmethod
    def select(versions, history, ctx):
        del history, ctx
        if not versions:
            raise ValueError("DarwinXComplementarySelector requires at least one version")
        return Selection(parent_id=versions[-1].snapshot_id)

    def _run_llm_first(self, req: dict[str, Any], ctx) -> Selection:
        cards = list(req.get("archive_cards") or ())
        valid_ids = {str(card.get("node_id") or "").strip() for card in cards if isinstance(card, dict)}
        valid_ids.discard("")
        max_attempts = int(
            req["proposer_max_attempts"]
            if req.get("proposer_max_attempts") is not None
            else self.max_attempts
        )
        user_prompt = prompt_templates.LLM_PARENT_SELECT_USER_TEMPLATE.format(
            step_idx=int(req.get("step_idx") or 1),
            archive_cards_json=json.dumps(cards, ensure_ascii=False, indent=2),
            collective_knowledge_block=str(req.get("collective_knowledge_block") or "")[:2000],
        )

        def _valid_parent(obj: dict[str, Any]) -> bool:
            picked = str(obj.get("node_id") or "").strip()
            if not picked:
                return False
            return (not valid_ids) or (picked in valid_ids)

        parsed, raw_reply = invoke_json_with_retry(
            ctx,
            "darwinx-parent-select",
            prompt_templates.LLM_PARENT_SELECT_SYSTEM_PROMPT,
            user_prompt,
            max_attempts,
            validator=_valid_parent,
        )
        selected_id = ""
        rationale = ""
        if isinstance(parsed, dict):
            selected_id = str(parsed.get("node_id") or "").strip()
            rationale = str(parsed.get("rationale") or "").strip()[:200]
        payload = {"node_id": selected_id, "rationale": rationale, "raw_reply": raw_reply[:200]}
        if ctx.record is not None:
            ctx.record("darwinx-parent-select", payload)
        return Selection(parent_id=selected_id)

    def run(self, request, ctx):
        """Return LLM-first parent selection or complementary 2-parent merge selection."""
        if isinstance(request, dict):
            if request.get("mode") == "llm_first":
                return self._run_llm_first(request, ctx)
            if "archive_cards" in request and ctx.llm is not None:
                return self._run_llm_first(request, ctx)
        if ctx.state is None:
            return super().run(request, ctx)
        retained = ctx.state.records(tiers=("retained",))
        if not retained:
            raise ValueError("DarwinXComplementarySelector requires at least one retained record")
        allow_pair = bool(getattr(request, "allow_pair", False))
        direction = str(ctx.config.get("direction", "maximize"))
        primary_metric = ctx.config.get("primary_metric")
        if allow_pair and len(retained) >= 2:
            pairs = complementary_parent_pairs(retained, top_k=1, direction=direction)
            if pairs:
                return ParentSelection(parent_ids=pairs[0], reasons=("complementary_merge", "complementary_merge"))
        top_ids = ctx.state.top_retained_ids(1, primary_metric=primary_metric, direction=direction)
        return Selection(parent_id=top_ids[0] if top_ids else retained[-1].snapshot_id)
