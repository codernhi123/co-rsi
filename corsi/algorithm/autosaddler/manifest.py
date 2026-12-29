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
        "autosaddler_diagnoser",
        "corsi.algorithm.autosaddler.operators.diagnose.autosaddler_diagnoser",
        "AutoSaddlerDiagnoser",
    ),
    (
        "optimize",
        "autosaddler_editor",
        "corsi.algorithm.autosaddler.operators.optimize.autosaddler_editor",
        "AutoSaddlerEditor",
    ),
)

READONLY_ROLES = (
    (
        "evolver",
        "autosaddler_evolver",
        "corsi.algorithm.autosaddler.operators.diagnose.autosaddler_evolver",
        "AutoSaddlerEvolver",
        False,
    ),
    (
        "reflector",
        "autosaddler_reflector",
        "corsi.algorithm.autosaddler.operators.diagnose.autosaddler_reflector",
        "AutoSaddlerReflector",
        False,
    ),
)
