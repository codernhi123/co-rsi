# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Agentic filesystem-browsing proposer for Meta-Harness layered on AgenticMutator."""

import json
import re
from contextvars import ContextVar
from typing import Any

from corsi.algorithm.ahe.operators.optimize.ahe_agentic_mutator import agent_reply, runtime_path
from corsi.algorithm.meta_harness.experience_fs import materialize_experience_dir
from corsi.algorithm.meta_harness.prompt_templates import (
    AGENTIC_FILESYSTEM_WORKFLOW,
    ANTI_OVERFITTING_RULES,
    ANTI_PARAMETER_TUNING_RULES,
    META_HARNESS_CORE_RULES,
    slot_focus_hint,
)
from corsi.contracts.models import DiagnosisReport, EditReceipt, EditTask
from corsi.orchestration.operator.optimize.agentic_mutator import AgenticMutator

_ACTIVE_META: ContextVar[dict[str, Any] | None] = ContextVar("_ACTIVE_META", default=None)


def parse_proposal_block(reply):
    """Extract optional <PROPOSAL> JSON metadata emitted by the coding-agent proposer."""
    tagged = re.findall(r"<PROPOSAL>(.*?)</PROPOSAL>", reply or "", flags=re.S)
    if not tagged:
        return None
    try:
        value = json.loads(tagged[-1].strip())
    except (ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


class MetaHarnessAgenticProposer(AgenticMutator):
    """Materialize full Meta-Harness experience filesystem under state/ for a coding agent."""

    session_scope = None

    def edit(self, workspace, request, ctx):
        if isinstance(request, EditTask):
            feedback = "\n".join(request.feedback)
            summary = f"{request.instruction}\n{feedback}".strip()
            diagnosis = DiagnosisReport(parent_snapshot_id=workspace.parent_id, summary=summary)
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
        token = _ACTIVE_META.set(dict(stage_notes or {}))
        try:
            super().optimize(
                candidate,
                diagnosis,
                ctx,
                shared_workspace=shared_workspace,
                evolution_tree=evolution_tree,
                stage_notes=stage_notes,
                coevolution_handoff=coevolution_handoff,
            )
        finally:
            _ACTIVE_META.reset(token)

    @staticmethod
    def prepare_session(workspace, state, prompt_file, ctx, *, meta=None):
        resolved_meta = dict(meta) if meta is not None else dict(_ACTIVE_META.get() or {})
        experience = resolved_meta.get("experience") or {}
        exp_dir = materialize_experience_dir(state, experience)
        slot_index = int(resolved_meta.get("slot_index", 1))
        candidates_per_iteration = int(resolved_meta.get("candidates_per_iteration", 1))
        recent_axes = list(resolved_meta.get("recent_axes") or ())
        anti_param = bool(resolved_meta.get("anti_parameter_tuning", True))
        anti_overfit = bool(resolved_meta.get("anti_overfitting", True))

        extra = [
            "",
            "## Meta-Harness proposer instructions",
            META_HARNESS_CORE_RULES.strip(),
        ]
        if anti_param:
            extra.append(ANTI_PARAMETER_TUNING_RULES.strip())
        if anti_overfit:
            extra.append(ANTI_OVERFITTING_RULES.strip())
        extra.append(
            AGENTIC_FILESYSTEM_WORKFLOW.format(
                experience_dir=exp_dir,
                slot_index=slot_index,
                candidates_per_iteration=candidates_per_iteration,
                slot_focus=slot_focus_hint(slot_index, candidates_per_iteration, recent_axes),
            ).strip()
        )
        current = prompt_file.read_text(encoding="utf-8")
        prompt_file.chmod(0o644)
        prompt_file.write_text(current + "\n" + "\n\n".join(extra) + "\n", encoding="utf-8")
        prompt_file.chmod(0o444)

    def prepare_delivery(self, candidate, before, after, state, log, ctx):
        after = {p: b for p, b in after.items() if p in before or not runtime_path(p)}
        reply = agent_reply(state, log, self.config["max_log_bytes"])
        proposal = parse_proposal_block(reply)
        if proposal is not None:
            ctx.record("meta-harness-proposal", proposal)
        return after
