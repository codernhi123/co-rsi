# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static operator and orchestrator manifest for skilladam."""

ORCHESTRATORS = {
    "skilladam": "corsi.algorithm.skilladam.orchestrator",
}

CHECKPOINTS = {
    "skilladam": "corsi.algorithm.skilladam.checkpoint",
}

OPERATORS = (
    (
        "diagnose",
        "skilladam_memory",
        "corsi.algorithm.skilladam.operators.diagnose.memory",
        "IssueTracker",
    ),
    (
        "optimize",
        "skilladam_proposal",
        "corsi.algorithm.skilladam.operators.optimize.proposal",
        "SkillProposal",
    ),
)
