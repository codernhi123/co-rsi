# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""HyperAgents (DGM-H) open-ended metacognitive self-modification algorithm package."""

from corsi.algorithm.hyperagents.config import (
    BASELINE_MODES,
    CHILD_PENALTY_MODES,
    PARENT_SCORE_SPLITS,
    PARENT_SELECTION_METHODS,
    normalize_config,
    prepare,
    staged_task_subsets,
)
from corsi.algorithm.hyperagents.operators import (
    HyperAgentsMetaDiagnose,
    HyperAgentsParentSelector,
    adjusted_score,
    choose_parent,
    parent_weights,
    score_weight,
)
from corsi.algorithm.hyperagents.orchestrator import Orchestrator

__all__ = [
    "BASELINE_MODES",
    "CHILD_PENALTY_MODES",
    "PARENT_SCORE_SPLITS",
    "PARENT_SELECTION_METHODS",
    "HyperAgentsMetaDiagnose",
    "HyperAgentsParentSelector",
    "Orchestrator",
    "adjusted_score",
    "choose_parent",
    "normalize_config",
    "parent_weights",
    "prepare",
    "score_weight",
    "staged_task_subsets",
]
