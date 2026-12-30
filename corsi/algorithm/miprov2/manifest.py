# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static operator and orchestrator manifest for miprov2."""

ORCHESTRATORS = {
    "miprov2": "corsi.algorithm.miprov2.orchestrator",
}

CHECKPOINTS = {
    "miprov2": "corsi.algorithm.miprov2.checkpoint",
}

OPERATORS = (
    (
        "diagnose",
        "miprov2_proposer",
        "corsi.algorithm.miprov2.operators.diagnose.miprov2_proposer",
        "MIPROv2Proposer",
    ),
    (
        "optimize",
        "miprov2_composer",
        "corsi.algorithm.miprov2.operators.optimize.miprov2_composer",
        "MIPROv2PromptComposer",
    ),
)
