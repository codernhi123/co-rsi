# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static operator and orchestrator manifest for memevolve."""

ORCHESTRATORS = {
    "memevolve": "corsi.algorithm.memevolve.orchestrator",
}

CHECKPOINTS = {
    "memevolve": "corsi.algorithm.memevolve.checkpoint",
}

OPERATORS = (
    (
        "diagnose",
        "memevolve_analyzer",
        "corsi.algorithm.memevolve.operators.diagnose.analyzer",
        "MemEvolveAnalyzer",
    ),
    (
        "optimize",
        "memevolve_generator",
        "corsi.algorithm.memevolve.operators.optimize.proposal",
        "MemEvolveGenerator",
    ),
)
