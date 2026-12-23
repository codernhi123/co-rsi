# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static operator and orchestrator manifest for autosaddler."""

ORCHESTRATORS = {
    "autosaddler": "corsi.algorithm.autosaddler.orchestrator",
}

CHECKPOINTS = {
    "autosaddler": "corsi.algorithm.autosaddler.checkpoint",
}

OPERATORS = (
    (
        "diagnose",
        "autosaddler_analyst",
        "corsi.algorithm.autosaddler.operators.diagnose.autosaddler_analyst",
        "AutoSaddlerAnalyst",
    ),
    (
        "optimize",
        "autosaddler_editor",
        "corsi.algorithm.autosaddler.operators.optimize.autosaddler_editor",
        "AutoSaddlerEditor",
    ),
)
