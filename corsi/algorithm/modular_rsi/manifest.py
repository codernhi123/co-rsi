# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static operator and orchestrator manifest for modular_rsi."""

ORCHESTRATORS = {
    "modular_rsi": "corsi.algorithm.modular_rsi.orchestrator",
}

CHECKPOINTS = {
    "modular_rsi": "corsi.algorithm.modular_rsi.checkpoint",
}

OPERATORS = (
    (
        "diagnose",
        "modular_rsi_analyzer",
        "corsi.algorithm.modular_rsi.operators.diagnose.modular_rsi_analyzer",
        "ModularRSIAnalyzer",
    ),
    (
        "optimize",
        "modular_rsi_editor",
        "corsi.algorithm.modular_rsi.operators.optimize.modular_rsi_editor",
        "ModularRSIEditor",
    ),
)
