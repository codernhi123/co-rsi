# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""General multi-step Agent source delivery through CandidateWorkspace."""

from corsi.contracts.interfaces import OptimizeOperator
from corsi.contracts.models import DiagnosisReport, DiagnosticFinding, EditReceipt, EditTask
from corsi.orchestration.operator._agent_workspace import (
    DEFAULT_OBJECTIVE,
    DELIVERY_SECTION,
    PLATFORM_DELIVERY_RULES,
    SERVICE_SECTION,
    TASK_TEMPLATE,
    AgentWorkspaceRunner,
    _AgentWorkspaceOperator,
    evidence_reference,
    implementation_digest,
    normalize_agent_workspace_config,
    normalize_instruction_object,
    service_factory,
)

normalize = normalize_agent_workspace_config

__all__ = [
    "DEFAULT_OBJECTIVE",
    "DELIVERY_SECTION",
    "PLATFORM_DELIVERY_RULES",
    "SERVICE_SECTION",
    "TASK_TEMPLATE",
    "AgentWorkspaceRunner",
    "AgenticMutator",
    "evidence_reference",
    "implementation_digest",
    "normalize",
    "normalize_instruction_object",
    "service_factory",
]


class AgenticMutator(_AgentWorkspaceOperator, OptimizeOperator):
    """OptimizeOperator backed by the shared composition-based AgentWorkspaceRunner."""

    def edit(self, workspace, request, ctx):
        if isinstance(request, EditTask):
            feedback = "\n".join(request.feedback)
            summary = f"{request.instruction}\n{feedback}".strip()
            findings = ()
            if request.focus_paths:
                focus_line = "FOCUS PATHS: " + ", ".join(request.focus_paths)
                summary = f"{focus_line}\n{summary}".strip()
                findings = (
                    DiagnosticFinding(
                        observation="Task-specified focus paths",
                        hypothesis=request.instruction,
                        task_ids=(),
                        paths=request.focus_paths,
                        components=(),
                        insufficient_evidence="",
                    ),
                )
            diagnosis = DiagnosisReport(
                parent_snapshot_id=workspace.parent_id,
                summary=summary,
                findings=findings,
            )
            self.optimize(
                workspace,
                diagnosis,
                ctx,
                shared_workspace=request.shared_workspace,
                evolution_tree=request.evolution_tree,
                stage_notes=request.stage_notes,
                coevolution_handoff=request.coevolution_handoff,
            )
            return EditReceipt(summary=diagnosis.summary[:200])
        handoff = getattr(request, "coevolution_handoff", None)
        if handoff is not None:
            self.optimize(workspace, request, ctx, coevolution_handoff=handoff)
        else:
            self.optimize(workspace, request, ctx)
        return EditReceipt(summary=request.summary[:200])

    def optimize(
        self,
        candidate,
        diagnosis,
        ctx,
        *,
        shared_workspace=None,
        evolution_tree=None,
        stage_notes=None,
        coevolution_handoff=None,
    ):
        self.run_workspace(
            candidate,
            diagnosis,
            ctx,
            shared_workspace=shared_workspace,
            evolution_tree=evolution_tree,
            stage_notes=stage_notes,
            coevolution_handoff=coevolution_handoff,
        )
