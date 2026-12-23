# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static operator and orchestrator manifest for evoprompt."""

ORCHESTRATORS = {
    "evoprompt": "corsi.algorithm.evoprompt.orchestrator",
}

CHECKPOINTS = {
    "evoprompt": "corsi.algorithm.evoprompt.checkpoint",
}

OPERATORS = (
    (
        "optimize",
        "evoprompt_evolver",
        "corsi.algorithm.evoprompt.operators.optimize.evoprompt_evolver",
        "EvoPromptEvolver",
    ),
)
