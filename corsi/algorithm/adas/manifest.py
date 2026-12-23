# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static operator and orchestrator manifest for adas."""

ORCHESTRATORS = {
    "adas": "corsi.algorithm.adas.orchestrator",
}

CHECKPOINTS = {
    "adas": "corsi.algorithm.adas.checkpoint",
}

OPERATORS = (
    (
        "diagnose",
        "adas_meta_agent",
        "corsi.algorithm.adas.operators.diagnose.adas_meta_agent",
        "ADASMetaAgent",
    ),
    (
        "optimize",
        "adas_code_applier",
        "corsi.algorithm.adas.operators.optimize.adas_code_applier",
        "ADASCodeApplier",
    ),
)
