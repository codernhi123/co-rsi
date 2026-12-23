# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AutoSaddler Editor OptimizeOperator: structured harness patching plus deterministic whole-file composition."""

from __future__ import annotations

import base64
import json
from typing import Any

from corsi.orchestration.operator.optimize.llm_patch_mutator import LLMPatchMutator


def _decode_plan(raw_plan: Any) -> dict[str, Any]:
    if isinstance(raw_plan, dict):
        return raw_plan
    if isinstance(raw_plan, str) and raw_plan.strip():
        try:
            parsed = json.loads(raw_plan)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            return {}
    return {}


class AutoSaddlerEditor(LLMPatchMutator):
    """Managed OptimizeOperator supporting deterministic multi-parent composition and phased harness patching."""

    method_instructions = (
        "Follow the AutoSaddler structured diagnosis and edit plan strictly. "
        "Edit ONLY files marked editable in Scope; leave readonly files untouched. "
        "Respect the active patch phase (Capability vs Steering): keep edits minimal, coherent, "
        "syntactically valid, and generalizable. When changing executable tools or parameters, keep "
        "agent-facing prompts/docstrings aligned. NEVER hardcode training case IDs, names, or answers."
    )
    train_only_context = True

    def optimize(self, candidate: Any, diagnosis: Any, ctx: Any) -> None:
        plan = _decode_plan(getattr(diagnosis, "plan", None))
        if plan.get("mode") == "compose":
            self._apply_deterministic_composition(candidate, plan, ctx)
            return
        super().optimize(candidate, diagnosis, ctx)

    @staticmethod
    def _apply_deterministic_composition(candidate: Any, plan: dict[str, Any], ctx: Any) -> None:
        writes = plan.get("writes") or {}
        deletes = plan.get("deletes") or ()
        applied_writes: list[str] = []
        applied_deletes: list[str] = []
        for path, encoded in sorted(writes.items()):
            raw = base64.b64decode(str(encoded).encode("ascii"))
            candidate.write_bytes(path, raw)
            applied_writes.append(path)
        for path in sorted(deletes):
            candidate.delete(path)
            applied_deletes.append(path)
        if ctx.record is not None:
            ctx.record(
                "autosaddler-composition-applied",
                {
                    "parent_ids": list(plan.get("parent_ids") or ()),
                    "component_sources": dict(plan.get("component_sources") or {}),
                    "writes": applied_writes,
                    "deletes": applied_deletes,
                },
            )
