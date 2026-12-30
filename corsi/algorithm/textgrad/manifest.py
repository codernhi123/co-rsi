# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static operator and orchestrator manifest for textgrad."""

ORCHESTRATORS = {
    "textgrad": "corsi.algorithm.textgrad.orchestrator",
}

CHECKPOINTS = {
    "textgrad": "corsi.algorithm.textgrad.checkpoint",
}

OPERATORS = (
    (
        "diagnose",
        "textgrad_backward",
        "corsi.algorithm.textgrad.operators.diagnose.textgrad_backward",
        "TextGradBackwardDiagnoser",
    ),
    (
        "optimize",
        "textgrad_updater",
        "corsi.algorithm.textgrad.operators.optimize.textgrad_updater",
        "TextGradOptimizer",
    ),
)
