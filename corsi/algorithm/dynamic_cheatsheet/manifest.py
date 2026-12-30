# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static operator and orchestrator manifest for dynamic_cheatsheet."""

ORCHESTRATORS = {
    "dynamic_cheatsheet": "corsi.algorithm.dynamic_cheatsheet.orchestrator",
}

CHECKPOINTS = {
    "dynamic_cheatsheet": "corsi.algorithm.dynamic_cheatsheet.checkpoint",
}

OPERATORS = (
    (
        "optimize",
        "dc_curator",
        "corsi.algorithm.dynamic_cheatsheet.operators.optimize.curator",
        "Curator",
    ),
)
