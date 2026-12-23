# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static operator and orchestrator manifest for opro."""

ORCHESTRATORS = {
    "opro": "corsi.algorithm.opro.orchestrator",
}

CHECKPOINTS = {
    "opro": "corsi.algorithm.opro.checkpoint",
}

OPERATORS = (
    (
        "diagnose",
        "opro_history",
        "corsi.algorithm.opro.operators.diagnose.opro_history_diagnoser",
        "OPROHistoryDiagnoser",
    ),
    ("optimize", "opro_text", "corsi.algorithm.opro.operators.optimize.opro_text", "OPROTextOptimizer"),
)
