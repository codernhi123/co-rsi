# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ModularRSI Editor OptimizeOperator: LLM harness editing plus deterministic Scope-checked rebase/merge."""

from __future__ import annotations

import base64
import json

from corsi.orchestration.operator.optimize.llm_patch_mutator import LLMPatchMutator


def _decode_plan(raw_plan) -> dict:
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


class ModularRSIEditor(LLMPatchMutator):
    """Managed OptimizeOperator supporting both LLM edits and deterministic disjoint rebase/composition."""

    method_instructions = (
        "Follow the ModularRSI proposal or repair specification strictly. "
        "Edit ONLY files marked editable within the active module scope; keep readonly files untouched. "
        "Never hardcode task IDs, task-specific filenames, or benchmark answers."
    )
    train_only_context = True

    def optimize(self, candidate, diagnosis, ctx):
        plan = _decode_plan(diagnosis.plan)
        if plan.get("mode") == "rebase_merge":
            self._apply_deterministic_merge(candidate, plan, ctx)
            return
        super().optimize(candidate, diagnosis, ctx)

    @staticmethod
    def _apply_deterministic_merge(candidate, plan: dict, ctx) -> None:
        writes = plan.get("writes") or {}
        deletes = plan.get("deletes") or ()
        applied_writes: list[str] = []
        applied_deletes: list[str] = []
        for path, encoded in sorted(writes.items()):
            raw = base64.b64decode(encoded.encode("ascii"))
            candidate.write_bytes(path, raw)
            applied_writes.append(path)
        for path in sorted(deletes):
            candidate.delete(path)
            applied_deletes.append(path)
        if ctx.record is not None:
            ctx.record(
                "rebase-merge-applied",
                {"writes": applied_writes, "deletes": applied_deletes},
            )
