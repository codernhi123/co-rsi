# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Task-owned original paper L1/L2 admission rules."""

import json
import math

from corsi.adapters.benchmark.paper.judge.decision import REQUIRED_SCORES, SKIPPED, l1_verdict
from corsi.adapters.benchmark.paper.judge.pairwise import OUTCOMES
from corsi.contracts.models import Decision
from corsi.contracts.validation import OperatorConfigurationError
from corsi.substrate.configuration import fields

L2_SUFFIX = ";l2_reference=parent"


def normalize_parameters(config, *, base_dir):
    value = fields(config, dict(l1_min_delta=0.0, accept_tie=False))
    delta = value["l1_min_delta"]
    if type(delta) not in (int, float) or not math.isfinite(delta) or delta < 0:
        raise OperatorConfigurationError("l1_min_delta must be a finite number >= 0")
    if not isinstance(value["accept_tie"], bool):
        raise OperatorConfigurationError("accept_tie must be a boolean")
    value["l1_min_delta"] = float(delta)
    return value


def decide(
    candidate: dict,
    parent: dict,
    *,
    pairwise_outcome: str,
    l1_min_delta: float = 0.0,
    accept_tie: bool = False,
):
    """candidate / parent: gate score dicts. pairwise_outcome: L2 outcome of candidate vs parent,

    or ``SKIPPED`` when the evaluator saw L1 already reject (then L1 must reject here too).
    """
    if pairwise_outcome not in OUTCOMES and pairwise_outcome != SKIPPED:
        raise ValueError(f"Invalid pairwise outcome {pairwise_outcome!r}")
    rejected = l1_verdict(candidate, parent, l1_min_delta=l1_min_delta)
    if rejected:
        return False, rejected
    if pairwise_outcome == SKIPPED:
        # evaluator and Gate disagree on L1 (e.g. different l1_min_delta): never promote without L2
        return False, "abstain:l2_skipped" + L2_SUFFIX
    if pairwise_outcome == "candidate_win":
        return True, "accept" + L2_SUFFIX
    if pairwise_outcome == "tie":
        return (True, "accept:tie" + L2_SUFFIX) if accept_tie else (False, "reject:tie" + L2_SUFFIX)
    if pairwise_outcome in ("position_conflict", "invalid"):
        return False, f"abstain:{pairwise_outcome}" + L2_SUFFIX
    return False, "reject:parent_win" + L2_SUFFIX


def admit(candidate_val, parent_val, *, pairwise, ctx, l1_min_delta=0.0, accept_tie=False):
    if pairwise is None:
        raise OperatorConfigurationError(
            "Paper Gate requires evaluation.pairwise (PaperPairwiseEvaluator)"
        )
    if not all(
        r["split"] in ("val", "gate") and r["complete"] for r in (candidate_val, parent_val)
    ):
        raise OperatorConfigurationError("Gate requires complete formal summaries")
    child, parent = candidate_val["metrics"], parent_val["metrics"]
    for scores in (child, parent):
        if any(
            type(scores.get(k)) not in (int, float) or not math.isfinite(scores[k])
            for k in REQUIRED_SCORES
        ):
            raise OperatorConfigurationError(
                f"Gate metrics must contain finite {list(REQUIRED_SCORES)}"
            )
    if not isinstance(pairwise, dict):
        raise OperatorConfigurationError("Pairwise report must be a mapping")
    try:
        accepted, reason = decide(
            child,
            parent,
            pairwise_outcome=pairwise.get("outcome"),
            l1_min_delta=l1_min_delta,
            accept_tie=accept_tie,
        )
    except ValueError as exc:
        raise OperatorConfigurationError(str(exc)) from exc
    facts = dict(
        parent=parent["l1_composite"],
        candidate=child["l1_composite"],
        l2=pairwise["outcome"],
        l1_min_delta=l1_min_delta,
    )
    return Decision(accepted, f"{reason};{json.dumps(facts, sort_keys=True)}")
