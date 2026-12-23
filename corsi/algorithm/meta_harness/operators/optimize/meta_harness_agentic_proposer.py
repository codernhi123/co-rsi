# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Agentic filesystem-browsing proposer for Meta-Harness layered on AgenticMutator."""

import json
import re

from corsi.algorithm.ahe.operators.optimize.ahe_agentic_mutator import agent_reply, runtime_path
from corsi.algorithm.meta_harness.experience_fs import materialize_experience_dir
from corsi.algorithm.meta_harness.prompt_templates import (
    AGENTIC_FILESYSTEM_WORKFLOW,
    ANTI_OVERFITTING_RULES,
    ANTI_PARAMETER_TUNING_RULES,
    META_HARNESS_CORE_RULES,
    slot_focus_hint,
)
from corsi.orchestration.operator.optimize.agentic_mutator import AgenticMutator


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

    @staticmethod
    def prepare_session(workspace, state, prompt_file, ctx):
        meta = dict(ctx.inputs) if getattr(ctx, "inputs", None) else {}
        experience = meta.get("experience") or {}
        exp_dir = materialize_experience_dir(state, experience)
        slot_index = int(meta.get("slot_index", 1))
        candidates_per_iteration = int(meta.get("candidates_per_iteration", 1))
        recent_axes = list(meta.get("recent_axes") or ())
        anti_param = bool(meta.get("anti_parameter_tuning", True))
        anti_overfit = bool(meta.get("anti_overfitting", True))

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
