# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Deterministic ADAS Optimize operator applying validated Meta Agent file operations."""

from __future__ import annotations

import json

from corsi.algorithm.adas.config import PLAN
from corsi.contracts.interfaces import OptimizeOperator
from corsi.contracts.models import DiagnosisReport, DiagnosticFinding, EditReceipt, EditTask
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.shared.file_operations import (
    FileOperationError,
    apply_operations,
    parse_operations,
)
from corsi.substrate.configuration import fields


class ADASCodeApplier(OptimizeOperator):
    """Apply the ADAS Meta Agent's proposed file operations directly to CandidateWorkspace."""

    retry_safe = True
    required_capabilities = ()

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(config, dict(objective=""))
        if not isinstance(result["objective"], str):
            raise ValueError("objective must be a string")
        return result

    def __init__(self, objective: str = ""):
        self.objective = objective

    def edit(self, workspace, request, ctx):
        if isinstance(request, EditTask):
            feedback = "\n".join(request.feedback)
            summary = f"{request.instruction}\n{feedback}".strip()
            findings = (
                (
                    DiagnosticFinding(
                        observation=request.instruction[:200] or "edit task",
                        hypothesis=summary[:200] or "apply requested edit",
                        task_ids=(),
                        paths=tuple(request.focus_paths),
                        components=(),
                        insufficient_evidence="",
                    ),
                )
                if request.focus_paths
                else ()
            )
            diagnosis = DiagnosisReport(
                parent_snapshot_id=workspace.parent_id,
                summary=summary,
                findings=findings,
            )
        else:
            diagnosis = request
        self.optimize(workspace, diagnosis, ctx)
        return EditReceipt(summary=diagnosis.summary[:200])

    def optimize(self, candidate, diagnosis, ctx):
        try:
            payload = json.loads(diagnosis.summary)
        except (TypeError, ValueError) as exc:
            if getattr(ctx, "llm", None) is not None:
                from corsi.orchestration.operator.optimize.llm_patch_mutator import LLMPatchMutator

                LLMPatchMutator(self.objective or "Apply the requested edit to the workspace.").optimize(
                    candidate, diagnosis, ctx
                )
                return
            raise InvalidOperatorOutput("ADAS code applier requires JSON diagnosis payload") from exc
        if not isinstance(payload, dict) or payload.get("schema") != PLAN:
            if getattr(ctx, "llm", None) is not None:
                from corsi.orchestration.operator.optimize.llm_patch_mutator import LLMPatchMutator

                LLMPatchMutator(self.objective or "Apply the requested edit to the workspace.").optimize(
                    candidate, diagnosis, ctx
                )
                return
            raise InvalidOperatorOutput(f"ADAS code applier requires diagnosis schema {PLAN!r}")

        raw_ops = payload.get("operations")
        if not isinstance(raw_ops, list):
            raise InvalidOperatorOutput("ADAS proposal payload must contain an operations list")

        try:
            operations = parse_operations(json.dumps({"operations": raw_ops}, ensure_ascii=False))
            apply_operations(candidate, operations)
        except (FileOperationError, ValueError, PermissionError, KeyError) as exc:
            if ctx.record is not None:
                ctx.record("adas-apply-error", {"kind": type(exc).__name__, "reason": str(exc)})
            raise InvalidOperatorOutput(f"Failed to apply ADAS proposal operations: {exc}") from exc

        if ctx.record is not None:
            ctx.record(
                "adas-applied-operations",
                {
                    "name": payload.get("name", ""),
                    "mode": payload.get("mode", "propose"),
                    "operation_count": len(operations),
                    "paths": [str(op.get("path") or "") for op in operations],
                },
            )
