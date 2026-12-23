# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Optional Coding-Agent Executor for Arbor layered on AgenticMutator."""

from __future__ import annotations

from corsi.algorithm.ahe.operators.optimize.ahe_agentic_mutator import runtime_path
from corsi.algorithm.arbor.prompt_templates import EXECUTOR_GUIDANCE_TEMPLATE
from corsi.orchestration.operator.optimize.agentic_mutator import AgenticMutator


class ArborAgenticExecutor(AgenticMutator):
    """Hypothesis-bound Coding Agent Executor operating inside CO-RSI's isolated workspace."""

    session_scope = None

    @staticmethod
    def prepare_session(workspace, state, prompt_file, ctx) -> None:
        meta = dict(ctx.inputs) if getattr(ctx, "inputs", None) else {}
        node_id = str(meta.get("arbor_node_id") or "leaf")
        depth = int(meta.get("arbor_node_depth", 2))
        attempt = int(meta.get("arbor_node_attempt", 1))
        hypothesis = str(meta.get("arbor_hypothesis") or "")
        ancestor_insights = str(meta.get("arbor_ancestor_insights") or "").strip()
        additional_context = str(meta.get("arbor_additional_context") or "").strip()
        resume_context = str(meta.get("arbor_resume_context") or "").strip()

        guidance = EXECUTOR_GUIDANCE_TEMPLATE.format(
            node_id=node_id,
            depth=depth,
            attempt=attempt,
            hypothesis=hypothesis,
            primary_metric=str(meta.get("primary_metric") or "score"),
            metric_direction=str(meta.get("metric_direction") or "maximize"),
            baseline_score=meta.get("baseline_score"),
            trunk_score=meta.get("trunk_score"),
            ancestor_insights=(ancestor_insights + "\n\n") if ancestor_insights else "",
            additional_context_block=(
                f"## Coordinator Implementation Hints\n\n{additional_context}\n\n"
                if additional_context
                else ""
            ),
            resume_context_block=(resume_context + "\n\n") if resume_context else "",
        )
        current = prompt_file.read_text(encoding="utf-8")
        prompt_file.chmod(0o644)
        prompt_file.write_text(current + "\n\n" + guidance.strip() + "\n", encoding="utf-8")
        prompt_file.chmod(0o444)

    @staticmethod
    def prepare_delivery(candidate, before, after, state, log, ctx):
        return {p: b for p, b in after.items() if p in before or not runtime_path(p)}
