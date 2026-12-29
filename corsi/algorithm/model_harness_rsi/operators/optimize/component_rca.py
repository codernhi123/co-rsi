# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Apply an evidence-backed component patch within the edit budget."""

from collections.abc import Mapping

from corsi.algorithm.model_harness_rsi.component_strategy import _Config
from corsi.algorithm.model_harness_rsi.operators.diagnose.component_rca import _context
from corsi.contracts.interfaces import OptimizeOperator
from corsi.contracts.models import DiagnosisReport, DiagnosticFinding, EditReceipt, EditTask
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.optimize._component_patch import _Patch
from corsi.orchestration.operator.optimize.targeted_component_mutator import TargetedComponentMutator
from corsi.orchestration.operator.shared.file_operations import FileOperationError


class ComponentOptimize(_Config, OptimizeOperator):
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
            self.optimize(workspace, diagnosis, ctx, coevolution_handoff=request.coevolution_handoff)
            return EditReceipt(summary=diagnosis.summary[:200])
        handoff = getattr(request, "coevolution_handoff", None)
        if handoff is not None:
            self.optimize(workspace, request, ctx, coevolution_handoff=handoff)
        else:
            self.optimize(workspace, request, ctx)
        return EditReceipt(summary=request.summary[:200])

    def optimize(self, candidate, diagnosis, ctx, *, coevolution_handoff=None):
        mapping = self.mapping(candidate.list_paths())
        ctx.record("component-map", dict(parent=diagnosis.parent_snapshot_id, components=mapping))
        names = {name for finding in diagnosis.findings for name in finding.components}
        focus_paths = sorted({path for finding in diagnosis.findings for path in finding.paths})
        if not names and not focus_paths:
            ctx.record("component-no-change", dict(reason="No grounded target component findings"))
            return
        effective_mapping = mapping
        if not names and focus_paths:
            editable_focus = [path for path in focus_paths if candidate.access(path) == "editable"]
            if not editable_focus:
                raise InvalidOperatorOutput("No editable target paths in focus_paths")
            if not effective_mapping:
                effective_mapping = {"focus": editable_focus}
        handoff = dict(coevolution_handoff) if isinstance(coevolution_handoff, Mapping) else None
        directive = ""
        if handoff and handoff.get("m_to_h_pruning_active"):
            directive = (
                "## Explicit M -> H Reverse Pruning Directive\n"
                f"System-1 4B JEV has been promoted ({handoff.get('model_promoted_total', 1)} time(s)). "
                "Prune redundant/defensive prompt & skill bloat, reduce unnecessary turns/"
                "after_tool need_more_hops over-gating, "
                "prevent wasted Turn-1 probes (`ls`/missing `rg`), "
                "and tighten exact concise <answer>...</answer> formatting. "
                "Target >= 15% token reduction while keeping EM non-decreasing and 100% retention of solved tasks "
                "(Pareto tie promotion triggers when token_ratio <= 0.92 and retention == 1.0)."
            )

        last_exc: Exception | None = None
        for retry_idx in range(2):
            patch = _Patch(candidate, self.policy["edit_budget"], agent_validator=self.validate_resource)
            retry_directive = directive
            if retry_idx > 0 and last_exc is not None:
                retry_directive = (
                    (directive + "\n\n" if directive else "")
                    + "## Patch Retry Correction\n"
                    + f"Your previous patch batch failed with `{type(last_exc).__name__}: {last_exc}`. "
                    + "Copy `old_text` verbatim from the current file contents in `files` so it matches "
                    + "exactly once, or use a `write` operation with the complete updated file content."
                )
            try:
                TargetedComponentMutator(self.policy["objective"], effective_mapping).optimize(
                    patch,
                    diagnosis,
                    _context(ctx, patch_envelope=True, coevolution_directive=retry_directive),
                )
                changed = patch.commit()
                if retry_idx > 0:
                    ctx.record(
                        "component-patch-retry-succeeded",
                        dict(attempt=retry_idx + 1, changed_paths=changed),
                    )
                ctx.record("component-patch", dict(operations=patch.operations, changed_paths=changed))
                return
            except FileOperationError as exc:
                last_exc = exc
                ctx.record(
                    "component-patch-retry",
                    dict(attempt=retry_idx + 1, reason=str(exc)),
                )
                if retry_idx == 1:
                    raise


# Deprecated class imports.
ComponentMutate = ComponentOptimize
